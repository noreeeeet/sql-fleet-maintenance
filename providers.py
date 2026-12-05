"""Azure public cloud and local demonstration providers."""
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from concurrent.futures import CancelledError
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

ARM = "https://management.azure.com"
SQL_API = "?api-version=2023-08-01"
METRICS = ("cpu_percent", "physical_data_read_percent", "log_write_percent")
ROW_LIMIT = 1000
read_cancel = ContextVar("read_cancel", default=None)
RESULT_BYTES = 2_000_000
INDEX_SOURCE = """ FROM sys.tables AS t
JOIN sys.schemas AS s ON s.schema_id = t.schema_id
JOIN sys.indexes AS i ON i.object_id = t.object_id
WHERE t.is_ms_shipped = 0 AND t.is_memory_optimized = 0
  AND i.type IN (1, 2) AND i.is_disabled = 0 AND i.is_hypothetical = 0"""
INDEX_CATALOG = "SELECT s.name, t.name, i.name" + INDEX_SOURCE
INDEX_NAMES = " AND s.name=? AND t.name=? AND i.name=?"
INDEX_PHYSICAL = """SELECT page_count, avg_fragmentation_in_percent, avg_page_space_used_in_percent
FROM sys.dm_db_index_physical_stats(DB_ID(), ?, ?, NULL, 'SAMPLED')
WHERE index_level=0 AND alloc_unit_type_desc='IN_ROW_DATA'"""


@dataclass(frozen=True)
class IndexDiagnosis:
    pages: int
    fragmentation: float | None
    density: float | None
    fill_factor: int
    scans: int | None
    page_locks: bool

    def assessment(self):
        if self.pages == 0 or self.fragmentation is None or self.density is None:
            return "defer", "リーフページの測定値がそろっていません。"
        if self.pages < 1000:
            return "skip", "1,000ページ未満で、物理配置を改善する効果が小さいと見込まれます。"
        if not self.scans:
            return "defer", "使用統計にスキャン実績がありません。統計のリセットや実際のクエリ負荷を確認してください。"
        sparse = self.density <= (self.fill_factor or 100) - 15
        if self.fragmentation < 5 and not sparse:
            return "skip", "断片化が少なく、設定したフィルファクターに対するページ密度の低下も小さい状態です。"
        if self.fragmentation >= 30 and sparse:
            return "rebuild", "スキャン実績があり、断片化とページ密度の低下がともに目立ちます。I/O遅延と作業時間を確認してください。"
        if not self.page_locks:
            return "defer", "ページロックが無効で再編成できません。実際の読み取り性能への影響を確認して再構築を検討してください。"
        return "reorganize", "スキャン実績があり、断片化またはページ密度に改善の余地があります。再編成後に効果を比較してください。"


    def advice(self):
        method, reason = self.assessment()
        labels = {"skip": "今回は見送り", "defer": "判断保留", "reorganize": "再編成を推奨", "rebuild": "再構築を検討"}
        return labels[method], reason


def now():
    return datetime.now(timezone.utc)


class SqlCancellation:
    """Statement handles belong to one approved batch and stay open during cancellation."""
    def __init__(self):
        self.requested = threading.Event()
        self.lock = threading.Lock()
        self.handles = set()

    def check(self):
        if self.requested.is_set():
            raise CancelledError("SQL の中断が要求されました")

    @contextmanager
    def watch(self, cancel):
        with self.lock:
            self.check()
            self.handles.add(cancel)
        try:
            yield
        finally:
            # A handle may only be closed or used for commit after cancel() returns.
            with self.lock:
                self.handles.remove(cancel)
        self.check()

    def interrupt(self):
        errors = []
        with self.lock:
            for cancel in self.handles:
                try:
                    cancel()
                except Exception as exc:
                    errors.append(str(exc))
        return errors


def identifier(name):
    if not name.strip() or len(name) > 128 or "\x00" in name:
        raise ValueError("SQL 識別子は 1～128 文字で指定してください")
    return "[" + name.replace("]", "]]") + "]"


def rebuild_sql(schema, table, index, method="rebuild"):
    target = f"ALTER INDEX {identifier(index)} ON {identifier(schema)}.{identifier(table)}"
    if method == "reorganize":
        return target + " REORGANIZE"
    if method != "rebuild":
        raise ValueError("インデックスの保守方法が不正です")
    return target + (" REBUILD WITH (ONLINE = ON (WAIT_AT_LOW_PRIORITY "
                     "(MAX_DURATION = 1 MINUTES, ABORT_AFTER_WAIT = SELF)), MAXDOP = 1)")


def record(raw):
    prop = raw["properties"]
    pool = raw["type"].lower().endswith("/elasticpools")
    parts = raw["id"].split("/")
    return dict(id=raw["id"], name=raw["name"], server=parts[8], kind="pool" if pool else "db",
                pool=prop.get("elasticPoolId") or "", uid=prop.get("databaseId") or "",
                state=prop.get("state" if pool else "status"), sku=raw.get("sku") or {},
                tags=raw.get("tags") or {})


def points(result):
    rows = []
    for item in result["value"]:
        if item.get("errorCode", "Success") != "Success":
            raise ValueError(f"メトリック取得失敗 {item.get('errorCode')}")
        for series in item["timeseries"]:
            for point in series["data"]:
                if point.get("maximum") is not None:
                    rows.append(dict(metric=item["name"]["value"], time=point["timeStamp"],
                                     maximum=point["maximum"], average=point.get("average")))
    return rows


def check_load(rows, ceiling):
    current = now()
    for metric in METRICS:
        recent = [r["maximum"] for r in rows if r["metric"] == metric and
                  timedelta(0) <= current - datetime.fromisoformat(r["time"].replace("Z", "+00:00"))
                  <= timedelta(minutes=5)]
        if not recent or any(not math.isfinite(v) or v >= ceiling for v in recent):
            raise ValueError(f"{metric} が欠測または上限 {ceiling}% 以上です")


def results(cursor):
    sets = []
    used = 0
    while True:
        if cursor.description:
            cols = [d[0] for d in cursor.description]
            data = []
            clipped = False
            for row in cursor:
                values = [v.hex() if isinstance(v, bytes) else v for v in row]
                cost = len(json.dumps(values, default=str, ensure_ascii=False).encode())
                if len(data) >= ROW_LIMIT or used + cost > RESULT_BYTES:
                    clipped = True
                    break
                data.append(values)
                used += cost
            sets.append(dict(columns=cols, rows=data, truncated=clipped))
        elif cursor.rowcount >= 0:
            sets.append(dict(affected=cursor.rowcount))
        if not hasattr(cursor, "nextset") or not cursor.nextset():
            break
    return sets


def azure_id(value, label):
    value = (value or "").strip()
    if not value:
        raise ValueError(f"{label} を入力してください")
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ValueError(f"{label} の形式を確認してください。8-4-4-4-12 桁の英数字（0～9、a～f）です") from None


@dataclass(frozen=True)
class Subscription:
    name: str
    tenant: str
    id: str
    account: str

    @property
    def scope(self):
        return f"{self.tenant}/{self.id}"


def subscription_choices(records, tenant="", account=""):
    choices = {}
    for item in records:
        if str(item.get("state", "")).lower() != "enabled":
            continue
        cloud = item.get("cloudName") or item.get("environmentName")
        if cloud and cloud != "AzureCloud":
            continue
        sub = azure_id(item.get("subscriptionId") or item.get("id"), "取得したサブスクリプション ID")
        directory = azure_id(tenant or item.get("tenantId"), "取得したテナント ID")
        owner = account or (item.get("user") or {}).get("name", "")
        choice = Subscription(item.get("displayName") or item.get("name") or sub, directory, sub, owner)
        choices[(choice.scope, owner)] = choice
    if not choices:
        raise ValueError("Azure Public Cloud でアクセスできる有効なサブスクリプションがありません。ログインしたアカウントと権限を確認してください")
    return sorted(choices.values(), key=lambda c: (c.name.casefold(), c.scope, c.account))


def cli_json(output):
    try:
        return json.loads(output)
    except UnicodeDecodeError:
        # The Windows CLI launcher can emit CP932 even when UTF-8 was requested.
        try:
            text = output.decode("cp932")
        except UnicodeDecodeError:
            raise ValueError("Azure CLI の出力を読み取れませんでした。UTF-8 または日本語 Windows の文字コード（CP932）が必要です") from None
        return json.loads(text)


def cli_subscriptions(login):
    executable = shutil.which("az")
    if not executable:
        raise ValueError("Azure CLI が見つかりません。端末に Azure CLI をインストールしてアプリを開き直すか、登録済みアプリで接続してください")
    # The desktop UI handles subscription selection; avoid terminal prompts in a windowed EXE.
    command = ["login"] if login else ["account", "list", "--all"]
    env = {**os.environ, "AZURE_CORE_LOGIN_EXPERIENCE_V2": "off", "PYTHONIOENCODING": "utf-8"}
    try:
        result = subprocess.run([executable, *command, "--only-show-errors", "-o", "json"],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=300 if login else 45,
                                cwd=os.environ.get("SystemRoot") if sys.platform == "win32" else "/",
                                env=env, creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    except subprocess.TimeoutExpired:
        raise ValueError("Azure CLI がタイムアウトしました。サインインをやり直してください") from None
    if result.returncode:
        try:
            detail = result.stderr.decode("utf-8-sig")
        except UnicodeDecodeError:
            detail = result.stderr.decode("cp932", errors="replace")
        raise ValueError(f"Azure CLI の認証を確認してください。\n{detail.strip()[-800:]}")
    try:
        records = cli_json(result.stdout)
    except json.JSONDecodeError:
        raise ValueError("Azure CLI の接続先一覧を JSON として読み取れませんでした") from None
    if not login and not records:
        raise ValueError("Azure CLI のログイン情報がありません。「Azure にログイン」を選んでください")
    return subscription_choices(records)


class ArmClient:
    def __init__(self, credential):
        self.credential = credential
        self.transport = threading.local()
        self.token_lock = threading.Lock()
        self.tokens = {}

    def access_token(self, scope):
        # Keep concurrent workers from launching duplicate browser/CLI authentication.
        with self.token_lock:
            cached = self.tokens.get(scope)
            if cached is None or cached.expires_on <= time.time() + 120:
                cached = self.credential.get_token(scope)
                self.tokens[scope] = cached
            return cached.token

    def request(self, url, body=None):
        if url.startswith("/"):
            url = ARM + url
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "management.azure.com":
            raise ValueError("ARM 応答の URL が不正です")
        if not hasattr(self.transport, "session"):
            import requests
            self.transport.session = requests.Session()
        for attempt in range(4):
            cancel = read_cancel.get() if body is None else None
            if cancel and cancel.is_set():
                raise CancelledError()
            token = self.access_token(ARM + "/.default")
            if cancel and cancel.is_set():
                raise CancelledError()
            response = self.transport.session.request(
                "GET" if body is None else "PATCH", url, json=body,
                headers={"Authorization": "Bearer " + token}, timeout=(10, 60), allow_redirects=False)
            if body is None and response.status_code in (429, 502, 503, 504) and attempt < 3:
                delay = int(response.headers.get("Retry-After", 2 ** attempt))
                if delay <= 60:
                    if cancel:
                        if cancel.wait(max(1, delay)):
                            raise CancelledError()
                    else:
                        time.sleep(max(1, delay))
                    continue
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"ARM HTTP {response.status_code} {response.text[:800]}")
            return response

    def listing(self, path, api_version=SQL_API):
        link = quote(path, safe="/") + api_version
        while link:
            page = self.request(link).json()
            yield from page["value"]
            link = page.get("nextLink")


def browser_subscriptions(client_id, tenant_hint=""):
    from azure.identity import InteractiveBrowserCredential
    credential = InteractiveBrowserCredential(client_id=azure_id(client_id, "アプリのクライアント ID"),
                                              tenant_id=azure_id(tenant_hint, "テナント ID") if tenant_hint else "organizations",
                                              redirect_uri="http://localhost:8400")
    record = credential.authenticate(scopes=[ARM + "/.default"])
    records = ArmClient(credential).listing("/subscriptions", "?api-version=2022-12-01")
    return subscription_choices(records, record.tenant_id, record.username), credential


class Azure(ArmClient):
    def __init__(self, scope, directory, *, credential=None, account=""):
        from azure.identity import AzureCliCredential
        self.tenant, self.sub = scope.split("/")
        self.account = account
        # az account get-access-token resolves the tenant from the selected subscription.
        super().__init__(credential or AzureCliCredential(subscription=self.sub))
        self.root = f"/subscriptions/{self.sub}/providers/Microsoft.Sql/servers"

    def check_sql_client(self):
        import pyodbc
        if "ODBC Driver 18 for SQL Server" not in pyodbc.drivers():
            raise ValueError("この端末に Microsoft ODBC Driver 18 for SQL Server (x64) が必要です")

    def inventory(self):
        items = []
        for server in self.listing(self.root):
            for kind in ("elasticPools", "databases"):
                for raw in self.listing(server["id"] + "/" + kind):
                    if raw["name"].lower() != "master" or kind == "elasticPools":
                        items.append(record(raw))
        return items

    def get(self, target):
        return record(self.request(quote(target["id"], safe="/") + SQL_API).json())

    def members(self, target):
        server = target["id"].rsplit("/", 2)[0]
        return sorted((r["id"].lower(), r["properties"].get("databaseId", ""))
                      for r in self.listing(server + "/databases")
                      if (r["properties"].get("elasticPoolId") or "").lower() == target["id"].lower())

    def metrics(self, rid, minutes):
        end = now()
        start = end - timedelta(minutes=minutes)
        timespan = f"{start:%Y-%m-%dT%H:%M:%SZ}/{end:%Y-%m-%dT%H:%M:%SZ}"
        args = urlencode({"api-version": "2023-10-01", "metricnames": ",".join(METRICS),
                          "timespan": timespan,
                          "aggregation": "Average,Maximum", "interval": "PT1M" if minutes <= 60 else "PT1H"})
        return points(self.request(quote(rid, safe="/") + "/providers/Microsoft.Insights/metrics?" + args).json())

    def scale(self, target, spec):
        path = quote(target["id"], safe="/") + SQL_API
        response = self.request(path, {"sku": spec["sku"]})
        op = (response.headers.get("Azure-AsyncOperation") or response.headers.get("Operation-Location")
              or response.headers.get("Location"))
        if response.status_code == 202 and not op:
            raise RuntimeError("Azure が変更を受理しましたが追跡 URL を確認できません")
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            if op:
                time.sleep(max(2, int(response.headers.get("Retry-After", 10))))
                response = self.request(op)
                doc = response.json() if response.content else {}
                status = str(doc.get("status", "")).lower()
                if status in ("failed", "canceled", "cancelled"):
                    raise RuntimeError(f"スケール操作 {status}: {str(doc.get('error', ''))[:600]}")
                if response.status_code == 202 or (status and status != "succeeded"):
                    continue
                op = None
            actual = self.get(target)
            if actual["state"] in ("Online", "Ready") and all(
                    actual["sku"].get(k) == v for k, v in spec["sku"].items()):
                return [{"sku": actual["sku"]}]
            time.sleep(10)
        raise TimeoutError("Azure の完了状態を確認できませんでした")

    def sql_connection(self, target):
        import pyodbc
        if not re.fullmatch(r"[A-Za-z0-9-]+", target["server"]):
            raise ValueError("論理サーバー名が不正です")
        token = self.access_token("https://database.windows.net/.default").encode("utf-16-le")
        database = "{" + target["name"].replace("}", "}}") + "}"
        connect = (f"Driver={{ODBC Driver 18 for SQL Server}};Server=tcp:{target['server']}.database.windows.net,1433;"
                   f"Database={database};Encrypt=yes;TrustServerCertificate=no;ConnectRetryCount=0;APP=SQL Fleet Maintenance")
        return pyodbc.connect(connect, attrs_before={1256: struct.pack("<I", len(token)) + token},
                              timeout=15, autocommit=False)

    def list_indexes(self, target, names=None, *, require_page_locks=False):
        with closing(self.sql_connection(target)) as db:
            db.timeout = 30
            cursor = db.cursor()
            verify_sql_target(cursor, target)
            catalog = INDEX_CATALOG + (" AND i.allow_page_locks=1" if require_page_locks else "")
            if names is not None:
                cursor.execute(catalog + INDEX_NAMES, *names)
            else:
                cursor.execute(catalog + " ORDER BY s.name, t.name, i.name")
            return [tuple(row) for row in cursor]

    @contextmanager
    def index_diagnostics(self, target):
        with closing(self.sql_connection(target)) as db:
            db.autocommit = True
            db.timeout = 60
            cursor = db.cursor()
            verify_sql_target(cursor, target)
            yield lambda names: self.read_index_diagnosis(cursor, names)

    def diagnose_index(self, target, names):
        with self.index_diagnostics(target) as diagnose:
            return diagnose(names)

    @staticmethod
    def read_index_diagnosis(c, names):
        c.execute("SELECT i.object_id, i.index_id, i.fill_factor, i.allow_page_locks"
                  + INDEX_SOURCE + INDEX_NAMES, *names)
        row = c.fetchone()
        if row is None or not row[0] or not row[1]:
            raise ValueError("選択したインデックスが見つかりません。候補を再取得してください。")
        obj, idx, fill, locks = row
        c.execute("SELECT user_scans FROM sys.dm_db_index_usage_stats WHERE database_id=DB_ID() "
                  "AND object_id=? AND index_id=?", obj, idx)
        usage = c.fetchone()
        cancel = read_cancel.get()
        if cancel and cancel.is_set():
            raise CancelledError()
        c.execute(INDEX_PHYSICAL, obj, idx)
        partitions = [r for r in c if r[0] > 0]
        pages = sum(r[0] for r in partitions)
        def weighted(column):
            if pages and all(r[column] is not None for r in partitions):
                return sum(r[0] * r[column] for r in partitions) / pages
            return None
        return IndexDiagnosis(pages, weighted(1), weighted(2), fill, usage[0] if usage else None, bool(locks))

    def execute(self, target, spec, cancellation=None):
        if spec["action"] == "scale":
            return self.scale(target, spec)
        with closing(self.sql_connection(target)) as db:
            db.timeout = spec["timeout"]
            c = db.cursor()
            with cancellation.watch(c.cancel) if cancellation else nullcontext():
                verify_sql_target(c, target)
                if cancellation:
                    cancellation.check()
                if spec.get("check"):
                    validate_check(c.execute(spec["check"]))
                if cancellation:
                    cancellation.check()
                c.execute(spec["sql"])
                output = results(c)
            db.commit()
            return output


def verify_sql_target(cursor, target):
    cursor.execute("SET XACT_ABORT ON; SET LOCK_TIMEOUT 5000; SET DEADLOCK_PRIORITY LOW; SELECT DB_NAME()")
    if cursor.fetchone()[0] != target["name"]:
        raise ValueError("SQL 接続先 DB が計画と異なります")


def validate_check(cursor):
    if not cursor.description or len(cursor.description) != 1:
        raise ValueError("事前条件は 1 列の結果が必要です")
    rows = cursor.fetchmany(2)
    if len(rows) != 1 or rows[0][0] != 1:
        raise ValueError("対象 DB の事前条件が成立しません")
    if hasattr(cursor, "nextset") and cursor.nextset():
        raise ValueError("事前条件は単一結果セットにしてください")


class Demo:
    company_names = ("aonagi", "tsukishiro", "mizunagi", "kohaku", "wakaba", "hoshimi", "kazahana", "yuzuriha")
    industries = ("logistics", "foods", "precision", "trading", "textiles", "housing", "systems")

    def __init__(self, scope, directory):
        self.directory = Path(directory) / "demo"
        self.directory.mkdir(exist_ok=True)
        self.pool = "/demo/servers/east/elasticPools/shared"
        self.catalog = self.directory / "catalog.sqlite"
        with closing(sqlite3.connect(self.catalog)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS sizes(id TEXT PRIMARY KEY, sku TEXT)")
            db.commit()

    def inventory(self):
        items = []
        with closing(sqlite3.connect(self.catalog)) as db:
            sizes = dict(db.execute("SELECT id,sku FROM sizes"))
        for i in range(1033):
            if i == 0:
                name = "shared"
            elif i == 1032:
                name = "platform_ops"
            else:
                company = self.company_names[(i - 1) % len(self.company_names)]
                industry = self.industries[(i - 1) % len(self.industries)]
                name = f"t{i:04}_{company}_{industry}"
            rid = self.pool if i == 0 else "/demo/servers/east/databases/" + name
            legacy_name = "Operations" if i == 1032 else f"Client{i:04}"
            stored_sku = sizes.get(rid) or sizes.get("/demo/servers/east/databases/" + legacy_name)
            pooled = i > 0 and i % 3 != 0
            items.append(dict(id=rid, server="east", name=name, kind="db" if i else "pool",
                              pool=self.pool if pooled else "", uid=f"demo-{i}", state="Online" if i else "Ready",
                              tags={"Role": "ClientDB"} if 0 < i < 1032 else {},
                              sku=json.loads(stored_sku) if stored_sku else
                              {"name": "ElasticPool" if pooled else "GP_Gen5", "capacity": 2}))
        return items

    def get(self, target):
        for item in self.inventory():
            if item["id"] == target["id"]:
                return item
        raise ValueError("デモ台帳に対象がありません。現在の DB 名で計画を作成してください")

    def members(self, target):
        return sorted((r["id"].lower(), r["uid"]) for r in self.inventory() if r["pool"] == target["id"])

    def metrics(self, rid, minutes):
        end = now()
        seed = hashlib.sha256(rid.encode()).digest()[0]
        return [dict(metric=m, time=(end - timedelta(minutes=n)).isoformat(),
                     average=10 + (seed + n + j) % 35, maximum=20 + (seed + n + j) % 35)
                for n in range(minutes - 1, -1, -1 if minutes <= 60 else -60) for j, m in enumerate(METRICS)]

    @contextmanager
    def index_diagnostics(self, target):
        yield lambda names: self.diagnose_index(target, names)

    def diagnose_index(self, target, names):
        if not self.list_indexes(target, names):
            raise ValueError("デモDBでインデックスを確認できません")
        if names[2] == "ix_orders_amount_id":
            return IndexDiagnosis(12500, 42.0, 69.0, 100, 78, True)
        return IndexDiagnosis(4800, 18.5, 88.0, 100, 42, True)

    def list_indexes(self, target, names=None, *, require_page_locks=False):
        path = self.directory / (target["uid"] + ".sqlite")
        if path.exists():
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                rows = db.execute("""SELECT 'dbo', tbl_name, name FROM sqlite_master
                    WHERE type='index' AND sql IS NOT NULL ORDER BY tbl_name, name""").fetchall()
        else:
            # Demo databases are provisioned on their first execution.
            rows = [("dbo", "orders", name) for name in ("ix_orders_amount", "ix_orders_amount_id")]
        return rows if names is None else [row for row in rows if row == names]

    def execute(self, target, spec, cancellation=None):
        if spec["action"] == "scale":
            with closing(sqlite3.connect(self.catalog)) as db:
                db.execute("INSERT OR REPLACE INTO sizes VALUES (?,?)", (target["id"], json.dumps(spec["sku"])))
                db.commit()
            return [{"sku": spec["sku"]}]
        path = self.directory / (target["uid"] + ".sqlite")
        new_database = not path.exists()
        with closing(sqlite3.connect(path)) as db:
            db.executescript("CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, amount INT);"
                             "CREATE INDEX IF NOT EXISTS ix_orders_amount ON orders(amount);"
                             "INSERT OR IGNORE INTO orders VALUES(1,1200),(2,800);")
            if new_database:
                db.execute("CREATE INDEX IF NOT EXISTS ix_orders_amount_id ON orders(amount, id)")
            db.execute("BEGIN")
            with cancellation.watch(db.interrupt) if cancellation else nullcontext():
                if spec.get("check"):
                    validate_check(db.execute(spec["check"]))
                if cancellation:
                    cancellation.check()
                if spec["action"] == "index":
                    row = db.execute("SELECT tbl_name FROM sqlite_master WHERE type='index' AND name=?",
                                     (spec["index"],)).fetchone()
                    if row != (spec["table"],) or spec["schema"] not in ("dbo", "main"):
                        raise ValueError("指定インデックスがありません")
                    if spec.get("index_method") == "reorganize":
                        output = [{"demo": "再編成の模擬実行"}]
                    else:
                        db.execute('REINDEX "' + spec["index"].replace('"', '""') + '"')
                        output = []
                else:
                    output = results(db.execute(spec["sql"]))
            db.commit()
            return output
