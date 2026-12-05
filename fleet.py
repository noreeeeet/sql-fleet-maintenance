"""Azure SQL フリートの運用 CLI。python fleet.py --help"""
import argparse
import csv
import getpass
import hashlib
import heapq
import json
import os
import re
import sqlite3
import sys
import uuid
from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, CancelledError, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path
from threading import Event, Lock

from providers import Azure, Demo, IndexDiagnosis, azure_id, check_load, now, read_cancel, rebuild_sql

DEFAULT_PARALLEL = 4
MAX_PARALLEL = 128
MAX_BATCH = 128


class PlanStopped(ValueError):
    """The operator stopped new work on this plan."""


def encode(value):
    return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)


def store(directory):
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "jobs.sqlite", timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS plans(
            id TEXT PRIMARY KEY, scope TEXT, created TEXT, expires TEXT, spec TEXT, digest TEXT, stop INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS tasks(
            plan TEXT, n INTEGER, target TEXT, status TEXT DEFAULT 'pending', result TEXT, error TEXT,
            PRIMARY KEY(plan,n));
        CREATE TABLE IF NOT EXISTS events(
            time TEXT, operator TEXT, plan TEXT, n INTEGER, event TEXT, detail TEXT);
    """)
    return db


@contextmanager
def writer(directory):
    # Dedicated SQLite lock file. OS releases the lock if the worker dies.
    with closing(sqlite3.connect(directory / "worker.lock.sqlite", timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise ValueError("この作業領域では別の実行処理が進行中です") from exc
        yield


def audit(db, plan, n, event, detail=""):
    db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)",
               (now().isoformat(), getpass.getuser(), plan, n, event, detail))


def scope_for(args):
    if not args.azure:
        if args.tenant or args.subscription:
            raise ValueError("Azure 接続には --azure が必要です")
        return "demo"
    if not args.tenant or not args.subscription:
        raise ValueError("--azure には --tenant と --subscription が必要です")
    return azure_id(args.tenant, "テナント ID") + "/" + azure_id(args.subscription, "サブスクリプション ID")


def provider(scope, directory):
    return Demo(scope, directory) if scope == "demo" else Azure(scope, directory)


def tag_pair(value):
    key, sep, val = value.partition("=")
    if not sep or not key or not val:
        raise ValueError("タグを KEY=VALUE で指定してください")
    return key, val


def choose(items, args):
    ids = list(args.id or [])
    if args.ids_file:
        ids.extend(s.strip() for s in args.ids_file.read_text(encoding="utf-8-sig").splitlines() if s.strip())
    requested = {s.casefold() for s in ids}
    if args.ids_file and not requested:
        raise ValueError("対象 ID ファイルが空です")
    if args.cmd == "plan" and not (requested or args.tag):
        raise ValueError("計画には --id / --ids-file または --tag を明示してください")
    tag = tag_pair(args.tag) if args.tag else None
    selected = []
    for r in items:
        if requested and r["id"].casefold() not in requested:
            continue
        if tag and r["tags"].get(tag[0]) != tag[1]:
            continue
        if args.server and r["server"].casefold() != args.server.casefold():
            continue
        if args.kind and r["kind"] != args.kind:
            continue
        if args.pool and r["pool"].rsplit("/", 1)[-1].casefold() != args.pool.casefold():
            continue
        if args.standalone and (r["kind"] != "db" or r["pool"]):
            continue
        selected.append(r)
    selected.sort(key=lambda r: r["id"].casefold())
    unique = {r["id"].casefold() for r in selected}
    if requested - unique:
        raise ValueError("対象が見つからないかフィルターと不一致です: " + ", ".join(sorted(requested - unique)[:5]))
    if len(selected) != len(unique):
        raise ValueError("Azure リソース ID が重複しています")
    return selected


def script(path):
    return validate_script(path.read_text(encoding="utf-8-sig"))


def validate_script(value):
    if not value.strip() or re.search(r"^\s*(?:GO(?:\s+\d+)?(?:\s*--.*)?|:[a-z]+\b.*)\s*$", value, re.I | re.M):
        raise ValueError("UTF-8 の単一バッチを指定してください。GO・sqlcmd 指令は使用できません")
    return value


def signature(scope, spec, targets):
    return hashlib.sha256(encode([scope, spec, targets]).encode()).hexdigest()


def resource_group_key(target):
    # Azure resource IDs include the subscription, resource group and server.
    return (target["pool"] or target["id"]).casefold()


def distribute_targets(targets, parallel):
    """Keep the canary first; mix busy pools with independent work across approval batches."""
    groups = defaultdict(deque)
    for i, target in enumerate(targets[1:]):
        groups[resource_group_key(target)].append((i, target))
    heap = [(-len(group), group[0][0], key) for key, group in groups.items()]
    heapq.heapify(heap)
    ordered = [targets[0]]
    while heap:
        wave = [heapq.heappop(heap) for _ in range(min(parallel, len(heap)))]
        for _, _, key in wave:
            group = groups[key]
            ordered.append(group.popleft()[1])
            if group:
                heapq.heappush(heap, (-len(group), group[0][0], key))
    return ordered


@dataclass(frozen=True)
class IndexFinding:
    target: dict
    names: tuple
    measured: str
    data: IndexDiagnosis | None
    error: str = ""

    def method(self):
        return self.data.assessment()[0] if self.data else "error"


def diagnose_indexes(api, targets, names, progress):
    findings = []
    total = len(targets) * len(names)
    cancel = read_cancel.get()
    for target in targets:
        if cancel and cancel.is_set():
            raise CancelledError()
        with ExitStack() as stack:
            try:
                diagnose = stack.enter_context(api.index_diagnostics(target))
            except CancelledError:
                raise
            except Exception as exc:
                findings.extend(IndexFinding(target, index, now().isoformat(), None, str(exc)[:2000]) for index in names)
                continue
            for index in names:
                if cancel and cancel.is_set():
                    raise CancelledError()
                progress(f"{len(findings) + 1:,} / {total:,} 件　{target['server']} / {target['name']}　{' / '.join(index)}")
                try:
                    data = diagnose(index)
                except CancelledError:
                    raise
                except Exception as exc:
                    finding = IndexFinding(target, index, now().isoformat(), None, str(exc)[:2000])
                else:
                    finding = IndexFinding(target, index, now().isoformat(), data)
                findings.append(finding)
    return findings


def diagnosed_targets(targets, findings):
    grouped = defaultdict(dict)
    for row in findings:
        method = row.method()
        if method not in ("reorganize", "rebuild"):
            raise ValueError("保守候補に該当する診断結果だけを選択してください")
        by_index = grouped[row.target["id"]]
        if row.names in by_index:
            raise ValueError("同じ対象インデックスが重複しています")
        by_index[row.names] = row
    expanded = []
    for target in targets:
        for row in grouped.pop(target["id"], {}).values():
            if row.target != target:
                raise ValueError("診断時と対象DBの構成が異なります")
            op = dict(schema=row.names[0], table=row.names[1], index=row.names[2], index_method=row.method())
            op["sql"] = rebuild_sql(*row.names, row.method())
            expanded.append(dict(target, index_work=dict(**op, measured=row.measured, diagnosis=asdict(row.data))))
    if not expanded or grouped:
        raise ValueError("診断済みの対象DB・インデックスを選択してください")
    return expanded


def create(db, api, scope, args, catalog=None):
    if catalog is None:
        catalog = api.inventory()
    targets = choose(catalog, args)
    if not targets:
        raise ValueError("対象が 0 件です")
    if args.canary:
        first = next((r for r in targets if r["id"].casefold() == args.canary.casefold()), None)
        if first is None:
            raise ValueError("--canary を対象内のリソース ID にしてください")
        targets.remove(first)
        targets.insert(0, first)
    spec = dict(action=args.action, ceiling=args.ceiling, batch=args.batch, timeout=args.timeout)
    if args.action == "scale":
        if len(targets) != 1 or targets[0]["pool"] or not args.sku or not args.capacity:
            raise ValueError("scale は単体 DB またはプール 1 件に --sku と --capacity を指定してください")
        target = targets[0]
        spec["sku"] = {"name": args.sku, "capacity": args.capacity}
        for key in ("family", "tier"):
            if target["sku"].get(key):
                spec["sku"][key] = target["sku"][key]
        if all(target["sku"].get(k) == v for k, v in spec["sku"].items()):
            raise ValueError("現在と同じ SKU です")
        if target["kind"] == "pool":
            spec["members"] = sorted([r["id"].lower(), r["uid"]] for r in catalog
                                     if r["pool"].lower() == target["id"].lower())
    else:
        spec["parallel"] = args.parallel
        parallel_slots = min(args.batch, args.parallel)
        if any(r["kind"] != "db" or r["name"].lower() == "master" for r in targets):
            raise ValueError("SQL と index の対象はユーザー DB に限定されます")
        if args.action == "index" and hasattr(args, "index_findings"):
            targets = diagnosed_targets(targets, args.index_findings)
            spec["diagnosed_indexes"] = True
        elif args.action == "index":
            if not all((args.schema, args.table, args.index)):
                raise ValueError("--schema --table --index が必要です")
            method = getattr(args, "index_method", "rebuild")
            spec.update(schema=args.schema, table=args.table, index=args.index, index_method=method,
                        sql=rebuild_sql(args.schema, args.table, args.index, method))
            if getattr(args, "index_from_catalog", False):
                spec["index_from_catalog"] = True
        else:
            if getattr(args, "sql_text", None):
                spec["sql"] = validate_script(args.sql_text)
            elif args.file:
                spec["sql"] = script(args.file)
            else:
                raise ValueError("--file に SQL ファイルを指定してください")
        if parallel_slots > 1:
            targets = distribute_targets(targets, parallel_slots)
        if args.check:
            spec["check"] = script(args.check)
        elif getattr(args, "check_text", None):
            spec["check"] = validate_script(args.check_text)
    if any(r["kind"] == "db" and not r["uid"] for r in targets):
        raise ValueError("DB 固有 ID を確認できない対象があります")
    plan = uuid.uuid4().hex[:12]
    created = now()
    digest = signature(scope, spec, targets)
    with db:
        db.execute("INSERT INTO plans(id,scope,created,expires,spec,digest) VALUES(?,?,?,?,?,?)",
                   (plan, scope, created.isoformat(), (created + timedelta(hours=args.hours)).isoformat(),
                    encode(spec), digest))
        db.executemany("INSERT INTO tasks(plan,n,target) VALUES(?,?,?)",
                       [(plan, i, encode(r)) for i, r in enumerate(targets, 1)])
        audit(db, plan, None, "planned", digest)
    return plan


def load(db, plan, scope):
    p = db.execute("SELECT * FROM plans WHERE id=? AND scope=?", (plan, scope)).fetchone()
    if not p:
        raise ValueError("この接続先の計画が見つかりません")
    rows = db.execute("SELECT n,target,status,error FROM tasks WHERE plan=? ORDER BY n", (plan,)).fetchall()
    return p, json.loads(p["spec"]), rows


def phase(p, spec, rows):
    if p["stop"] or any(r["status"] not in ("pending", "done") for r in rows):
        return [], None
    pending = [r for r in rows if r["status"] == "pending"]
    if pending and pending[0]["n"] > 1 and spec.get("parallel", 1) > 1:
        # A partly completed parallel batch can have holes. Keep its original boundary.
        last = 1 + ((pending[0]["n"] - 2) // spec["batch"] + 1) * spec["batch"]
        batch = [r for r in pending if r["n"] <= last]
    else:
        batch = pending[:1 if len(pending) == len(rows) else spec["batch"]]
    if not batch or p["expires"] <= now().isoformat():
        return [], None
    token = f"{p['id']}-{p['digest'][:8]}-{batch[0]['n']}-{batch[-1]['n']}"
    if spec.get("parallel", 1) > 1:
        members = encode([row["n"] for row in batch]).encode()
        token += "-" + hashlib.sha256(members).hexdigest()[:12]
    return batch, token


def task_label(target):
    op = target.get("index_work")
    if op:
        return f"{target['id']}　{op['sql']}"
    return target["id"]


def show(db, plan, scope, full):
    p, spec, rows = load(db, plan, scope)
    batch, token = phase(p, spec, rows)
    print(f"計画 {plan}   接続先 {scope}   期限 UTC {p['expires']}   停止 {bool(p['stop'])}")
    print("操作", encode({k: v for k, v in spec.items() if k not in ("members", "sql", "check")}))
    if "members" in spec:
        print(f"プール配下の影響対象 {len(spec['members'])} DB")
        if full:
            for name, uid in spec["members"]:
                print("  ", name, uid)
    for k in ("check", "sql"):
        if k in spec:
            print(k, "\n" + spec[k])
    print("対象", len(rows), "件", encode(Counter(r["status"] for r in rows)))
    for r in rows if full else (batch[:5] or rows[:1]):
        t = json.loads(r["target"])
        print(r["n"], r["status"], task_label(t), encode(t["sku"]), r["error"] or "")
    if token:
        print(f"次回 {batch[0]['n']}～{batch[-1]['n']} 件目の未実行 {len(batch)} 件   承認文字列 {token}")
    if not full:
        print("全対象とプール配下の内訳は show --all で確認できます")


def preflight(api, target, spec):
    actual = api.get(target)
    if actual != target or actual["state"] not in ("Online", "Ready"):
        raise ValueError("計画作成後に構成が変化したか、対象が稼働状態ではありません")
    if "members" in spec and list(map(list, api.members(target))) != spec["members"]:
        raise ValueError("プールの所属 DB が計画と異なります")
    if spec["action"] != "scale":
        for rid in filter(None, (target["id"], target["pool"])):
            check_load(api.metrics(rid, 10), spec["ceiling"])
    reorganize = spec.get("index_method") == "reorganize"
    if spec.get("index_from_catalog") or reorganize:
        names = (spec["schema"], spec["table"], spec["index"])
        if reorganize and not api.list_indexes(target, names, require_page_locks=True):
            raise ValueError(f"{target['server']} / {target['name']} で対象の存在とページロック許可を確認できず、再編成を停止しました")
        if not reorganize and not api.list_indexes(target, names):
            raise ValueError(f"{target['server']} / {target['name']} で再構築対象 {names} を確認できません")


def run_target(directory, api, plan, n, target, spec, halt, journal_lock, cancellation=None):
    # Each worker owns its journal connection. No SQLite transaction spans network I/O.
    with closing(sqlite3.connect(directory / "jobs.sqlite", timeout=10)) as db:
        if halt.is_set():
            return False
        if db.execute("SELECT stop FROM plans WHERE id=?", (plan,)).fetchone()[0]:
            halt.set()
            raise PlanStopped("未開始分を停止しました")
        try:
            if spec.get("diagnosed_indexes"):
                target = target.copy()
                work = target.pop("index_work")
                spec = dict(spec, index_from_catalog=True, **work)
            preflight(api, target, spec)
        except BaseException as exc:
            halt.set()
            with journal_lock, db:
                audit(db, plan, n, "preflight-blocked", str(exc)[:2000])
            raise
        with journal_lock, db:
            db.execute("BEGIN IMMEDIATE")
            stopped, expiry = db.execute("SELECT stop,expires FROM plans WHERE id=?", (plan,)).fetchone()
            if halt.is_set():
                return False
            if stopped:
                halt.set()
                raise PlanStopped("未開始分を停止しました")
            if expiry <= now().isoformat():
                halt.set()
                raise ValueError("計画の期限に到達したため後続処理を停止しました")
            claimed = db.execute("UPDATE tasks SET status='running' WHERE plan=? AND n=? AND status='pending'",
                                 (plan, n))
            if claimed.rowcount != 1:
                halt.set()
                raise ValueError("対象の実行状態が変わりました")
            audit(db, plan, n, "started", target["id"])
        try:
            result = api.execute(target, spec, cancellation) if cancellation else api.execute(target, spec)
            output = encode(result)
            with journal_lock, db:
                db.execute("UPDATE tasks SET status='done',result=? WHERE plan=? AND n=?", (output, plan, n))
                audit(db, plan, n, "done")
        except BaseException as exc:
            halt.set()
            with journal_lock, db:
                db.execute("UPDATE tasks SET status='unknown',error=? WHERE plan=? AND n=?",
                           (str(exc)[:2000], plan, n))
                audit(db, plan, n, "unknown", str(exc)[:2000])
            raise
        return True


def run_batch(directory, api, plan, batch, spec, rows, progress, cancellation=None):
    remaining = [(row["n"], json.loads(row["target"])) for row in batch]
    limit = min(len(batch), spec.get("parallel", 1))
    finished = sum(row["status"] == "done" for row in rows)
    halt = Event()
    # SQLite has one writer. Queue short journal transactions in-process, even at 128 workers.
    journal_lock = Lock()
    active = {}
    busy_groups = set()
    stopped = None
    with ThreadPoolExecutor(max_workers=limit) as executor:
        try:
            while remaining or active:
                for item in remaining.copy():
                    if halt.is_set() or len(active) >= limit:
                        break
                    n, target = item
                    key = resource_group_key(target)
                    if key in busy_groups:
                        continue
                    future = executor.submit(run_target, directory, api, plan, n, target, spec, halt, journal_lock, cancellation)
                    active[future] = (key, target)
                    busy_groups.add(key)
                    remaining.remove(item)
                if not active:
                    break
                completed, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in completed:
                    key, target = active.pop(future)
                    busy_groups.remove(key)
                    try:
                        applied = future.result()
                    except PlanStopped as exc:
                        stopped = exc
                        continue
                    if applied:
                        finished += 1
                        if progress:
                            progress(f"{finished}/{len(rows)} 完了 {target['name']}")
                        else:
                            print(f"{finished}/{len(rows)} 完了 {target['id']}", flush=True)
        finally:
            # Also prevents workers still in preflight from starting on Ctrl+C.
            # The executor drains admitted operations before releasing the workspace lock.
            halt.set()
    if stopped:
        raise stopped


def unconfirmed_task(db, scope):
    return db.execute("""SELECT t.plan,t.n FROM tasks t JOIN plans p ON p.id=t.plan
        WHERE p.scope=? AND t.status IN ('running','unknown') ORDER BY p.created,t.n LIMIT 1""", (scope,)).fetchone()


def run(db, api, scope, directory, args, progress=None, cancellation=None):
    with writer(directory):
        p, spec, rows = load(db, args.plan, scope)
        if p["stop"]:
            raise PlanStopped("この計画は停止済みです")
        if signature(scope, spec, [json.loads(r["target"]) for r in rows]) != p["digest"]:
            raise ValueError("計画のハッシュが一致しません")
        batch, token = phase(p, spec, rows)
        if not batch or args.approve != token:
            raise ValueError("開始できません。show で状態、期限、承認文字列を確認してください")
        uncertain = unconfirmed_task(db, scope)
        if uncertain:
            raise ValueError(f"計画 {uncertain[0]} の対象 #{uncertain[1]} は結果未確認です。対象で反映状況を調べ、"
                             "計画の「対象ごとの状態」から確認結果を記録してください（CLI は resolve）。")
        if spec["action"] != "scale" and isinstance(api, Azure):
            api.check_sql_client()
        with db:
            audit(db, args.plan, None, "approved", token + " " + getattr(api, "account", ""))
        run_batch(directory, api, args.plan, batch, spec, rows, progress, cancellation)
        if not progress:
            show(db, args.plan, scope, False)


def export(db, args, scope):
    _, spec, _ = load(db, args.plan, scope)
    fields = ("resource_id", "status", "set", "row", "columns", "values", "truncated", "detail")
    diagnosed = spec.get("diagnosed_indexes")
    if diagnosed:
        fields += ("schema", "table", "index", "index_method", "measured")
    with args.out.open("x", encoding="utf-8-sig" if args.csv else "utf-8", newline="") as f:
        csvout = csv.writer(f)
        if args.csv:
            csvout.writerow(fields)
        for row in db.execute("SELECT * FROM tasks WHERE plan=? ORDER BY n", (args.plan,)):
            resource = json.loads(row["target"])
            target = resource["id"]
            data = json.loads(row["result"] or "[]")
            if not args.csv:
                record = dict(resource_id=target, status=row["status"], results=data, error=row["error"])
                if diagnosed:
                    record["index_work"] = resource["index_work"]
                print(encode(record), file=f)
                continue
            for i, s in enumerate(data or [{}], 1):
                for j, values in enumerate(s.get("rows") or [None], 1):
                    extra = tuple(resource["index_work"][k] for k in fields[8:]) if diagnosed else ()
                    csvout.writerow((target, row["status"], i, j if values is not None else "",
                                     encode(s.get("columns", [])), encode(values), s.get("truncated", False),
                                     encode(row["error"] or {k:v for k,v in s.items() if k not in ("columns","rows","truncated")})) + extra)


def bounded(lo, hi):
    def parse(value):
        n = int(value)
        if not lo <= n <= hi:
            raise argparse.ArgumentTypeError(f"{lo}～{hi} の範囲で指定してください")
        return n
    return parse


def resolve(db, directory, plan, number, observed, note):
    if observed not in ("applied", "not-applied", "partial") or not note.strip():
        raise ValueError("適用状況と照合根拠を指定してください")
    with writer(directory), db:
        updated = db.execute("""UPDATE tasks SET status=? WHERE plan=? AND n=?
            AND status IN ('running','unknown')""", ("verified-" + observed, plan, number))
        if not updated.rowcount:
            raise ValueError("照合対象の状態・番号が一致しません")
        db.execute("UPDATE plans SET stop=1 WHERE id=?", (plan,))
        audit(db, plan, number, "verified-" + observed, note)


def parser():
    p = argparse.ArgumentParser(description="Azure SQL メンテナンス / 既定はローカルデモ")
    p.add_argument("--azure", action="store_true", help="Azure Public Cloud に接続")
    p.add_argument("--tenant", help="Entra テナント ID")
    p.add_argument("--subscription", help="サブスクリプション ID")
    p.add_argument("--state", type=Path, default=Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SqlFleet",
                   help="計画・結果のローカル保存先")
    sub = p.add_subparsers(dest="cmd", required=True)
    inv = sub.add_parser("inventory", help="DB・プールの台帳を取得")
    inv.add_argument("--ids-only", action="store_true")
    met = sub.add_parser("metrics", help="リソースの負荷時系列を表示")
    met.add_argument("--id", required=True)
    met.add_argument("--minutes", type=bounded(5, 10080), default=60)
    plan = sub.add_parser("plan", help="変更内容と対象を固定")
    plan.add_argument("action", choices=("sql", "index", "scale"))
    plan.add_argument("--index-method", choices=("reorganize", "rebuild"), default="rebuild",
                      help="インデックス保守方法。従来の計画は rebuild")
    for cmd in (inv, plan):
        cmd.add_argument("--id", action="append", help="完全なリソース ID。複数指定可")
        cmd.add_argument("--ids-file", type=Path, help="UTF-8、1 行 1 リソース ID")
        cmd.add_argument("--server")
        cmd.add_argument("--kind", choices=("db","pool"))
        cmd.add_argument("--pool", help="所属プール名")
        cmd.add_argument("--standalone", action="store_true")
        cmd.add_argument("--tag", help="Azure タグ KEY=VALUE")
    plan.add_argument("--file", type=Path, help="実行する SQL")
    plan.add_argument("--check", type=Path, help="事前条件 SQL。成立時は単一行単一列の数値 1")
    for field in ("schema","table","index","sku","canary"):
        plan.add_argument("--" + field)
    plan.add_argument("--capacity", type=bounded(1, 100000))
    plan.add_argument("--batch", type=bounded(1, MAX_BATCH), default=20)
    plan.add_argument("--parallel", type=bounded(1, MAX_PARALLEL), default=DEFAULT_PARALLEL,
                      help="SQL・再構築の最大同時 DB 数。同一プールは常に 1 件")
    plan.add_argument("--timeout", type=bounded(1, 3600), default=120)
    plan.add_argument("--ceiling", type=bounded(1, 100), default=80)
    plan.add_argument("--hours", type=bounded(1, 48), default=8)
    sub.add_parser("list", help="計画一覧")
    for name, desc in (("show","計画と次の承認文字列"),("run","承認した範囲を実行"),("stop","後続対象を停止"),
                       ("results","集約結果を出力"),("audit","実行履歴"),("resolve","結果不明を実態と照合して記録")):
        c = sub.add_parser(name, help=desc)
        c.add_argument("plan")
        if name == "show":
            c.add_argument("--all", action="store_true")
        if name == "run":
            c.add_argument("--approve", required=True)
        if name == "results":
            c.add_argument("--out", type=Path, required=True)
            c.add_argument("--csv", action="store_true")
        if name == "resolve":
            c.add_argument("--number", type=int, required=True)
            c.add_argument("--observed", choices=("applied", "not-applied","partial"), required=True)
            c.add_argument("--note", required=True)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    scope = scope_for(args)
    with closing(store(args.state)) as db:
        if args.cmd in ("inventory","metrics","plan","run"):
            api = provider(scope, args.state)
        if args.cmd == "inventory":
            for r in choose(api.inventory(), args):
                print(r["id"] if args.ids_only else encode(r))
        elif args.cmd == "metrics":
            item = next((r for r in api.inventory() if r["id"].casefold() == args.id.casefold()), None)
            if not item:
                raise ValueError("指定リソースが台帳にありません")
            data = api.metrics(item["id"], args.minutes)
            if not data:
                raise ValueError("指定期間の測定値がありません")
            for point in data:
                print(encode(point))
        elif args.cmd == "plan":
            plan = create(db, api, scope, args)
            show(db, plan, scope, False)
        elif args.cmd == "list":
            for r in db.execute("SELECT id,created,expires,stop FROM plans WHERE scope=? ORDER BY created DESC", (scope,)):
                print(encode(dict(r)))
        elif args.cmd == "run":
            run(db, api, scope, args.state, args)
        else:
            load(db, args.plan, scope)
            if args.cmd == "show":
                show(db, args.plan, scope, args.all)
            elif args.cmd == "results":
                export(db, args, scope)
            elif args.cmd == "audit":
                for r in db.execute("SELECT * FROM events WHERE plan=? ORDER BY rowid", (args.plan,)):
                    print(encode(dict(r)))
            elif args.cmd == "stop":
                with db:
                    db.execute("UPDATE plans SET stop=1 WHERE id=?", (args.plan,))
                    audit(db, args.plan, None, "stopped")
                print("停止を記録しました。開始済みの対象があれば、その処理後に停止します")
            elif args.cmd == "resolve":
                resolve(db,args.state,args.plan,args.number,args.observed,args.note)
                print("照合結果を保存し、計画を終了しました。残件は新規計画で指定してください")


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        print(f"停止: {error or '中断'}", file=sys.stderr)
        sys.exit(1)
