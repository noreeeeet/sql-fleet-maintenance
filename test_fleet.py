import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import fleet
import providers


class SignInTests(unittest.TestCase):
    tenant = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    sub = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

    def test_cli_token_commands_use_only_the_selected_subscription(self):
        api = providers.Azure(f"{self.tenant}/{self.sub}", None)
        output = json.dumps({"accessToken": "test-token", "expires_on": int(time.time()) + 600})
        with patch("shutil.which", return_value="az"), patch("subprocess.check_output", return_value=output) as run:
            for resource in (providers.ARM, "https://database.windows.net"):
                self.assertEqual("test-token", api.access_token(resource + "/.default"))
                argv = run.call_args.args[0]
                self.assertEqual(["account", "get-access-token"], argv[1:3])
                self.assertEqual(self.sub, argv[argv.index("--subscription") + 1])
                self.assertNotIn("--tenant", argv)
                self.assertEqual(resource, argv[argv.index("--resource") + 1])

    def test_cli_japanese_subscription_names(self):
        name = "本番環境・物流"
        owner = "運用 太郎"
        profile = dict(tenantId=self.tenant, id=self.sub, state="Enabled", name=name, user={"name":owner})
        text = json.dumps([profile],ensure_ascii=False)
        with patch("providers.shutil.which",return_value="az"), patch("providers.subprocess.run") as run:
            for encoding in ("cp932","utf-8","utf-8-sig","utf-16"):
                data = text.encode(encoding)
                if encoding == "cp932":
                    data = b" " * (255 - data.index(name.encode("cp932"))) + data
                    self.assertEqual(0x96, data[255])
                for login in (False, True):
                    with self.subTest(encoding=encoding,login=login):
                        run.return_value = SimpleNamespace(returncode=0,stdout=data)
                        self.assertEqual([providers.Subscription(name,self.tenant,self.sub,owner)],
                                         providers.cli_subscriptions(login))
            run.return_value = SimpleNamespace(returncode=1,stderr="本番環境の認証エラー".encode("cp932"))
            with self.assertRaisesRegex(ValueError,"本番環境の認証エラー"):
                providers.cli_subscriptions(False)
            run.return_value = SimpleNamespace(returncode=0,stdout=b'["\x81"]')
            with self.assertRaisesRegex(ValueError,"Azure CLI の出力"):
                providers.cli_subscriptions(False)

    def test_cli_discovery_and_missing_session(self):
        item = dict(name="Demo", tenantId=self.tenant, id=self.sub, state="Enabled",
                    cloudName="AzureCloud", user={"name":"operator"})
        output = [item, item, dict(item,state="Disabled"), dict(item,cloudName="AzureChinaCloud")]
        with patch("providers.shutil.which",return_value="az"), patch("providers.subprocess.run") as run:
            run.return_value = SimpleNamespace(returncode=0,stdout=json.dumps(output).encode())
            choices = providers.cli_subscriptions(True)
            self.assertEqual([providers.Subscription("Demo",self.tenant,self.sub,"operator")],choices)
            self.assertEqual("login",run.call_args.args[0][1])
            run.return_value.stdout = b"[]"
            with self.assertRaisesRegex(ValueError,"ログイン情報がありません"):
                providers.cli_subscriptions(False)
        with patch("providers.shutil.which",return_value=None),self.assertRaisesRegex(ValueError,"インストール"):
            providers.cli_subscriptions(True)

    def test_browser_discovers_ids_and_reuses_selected_account(self):
        item = dict(displayName="Accounting", subscriptionId=self.sub, state="Enabled")
        with patch("azure.identity.InteractiveBrowserCredential") as browser, \
             patch.object(providers.ArmClient,"listing",return_value=[item]) as listing:
            credential = browser.return_value
            credential.authenticate.return_value = SimpleNamespace(tenant_id=self.tenant,username="operator")
            choices, authenticated = providers.browser_subscriptions(self.sub)
            self.assertEqual("organizations",browser.call_args.kwargs["tenant_id"])
            listing.assert_called_once_with("/subscriptions","?api-version=2022-12-01")
            self.assertEqual(self.tenant+"/"+self.sub,choices[0].scope)
            api = providers.Azure(choices[0].scope,None,credential=authenticated,account=choices[0].account)
            self.assertIs(api.credential,credential)
            self.assertEqual("operator",api.account)
            credential.authenticate.assert_called_once()
        with self.assertRaisesRegex(ValueError,"クライアント ID"):
            providers.browser_subscriptions("")
        with self.assertRaisesRegex(ValueError,"テナント ID"):
            providers.browser_subscriptions(self.sub,"bad id")


class AzureSqlCancelTests(unittest.TestCase):
    def test_cancel_uses_active_cursor_and_prevents_commit(self):
        from concurrent.futures import CancelledError, ThreadPoolExecutor
        api = providers.Azure("tenant/sub", None, credential=Mock())
        handle = providers.SqlCancellation()
        running = threading.Event()
        release = threading.Event()
        with patch("pyodbc.connect") as connect, patch.object(api,"access_token",return_value="token"):
            db = connect.return_value
            cursor = db.cursor.return_value
            cursor.fetchone.return_value = ("orders",)
            cursor.description = None
            cursor.rowcount = 1
            cursor.nextset.return_value = False
            def execute(sql):
                if sql == "UPDATE orders SET amount=1":
                    running.set()
                    self.assertTrue(release.wait(5))
            cursor.execute.side_effect = execute
            cursor.cancel.side_effect = release.set
            with ThreadPoolExecutor(1) as workers:
                future = workers.submit(api.execute, {"server":"test","name":"orders"},
                                        {"action":"sql","sql":"UPDATE orders SET amount=1","timeout":30}, handle)
                self.assertTrue(running.wait(5))
                handle.requested.set()
                self.assertEqual([], handle.interrupt())
                with self.assertRaises(CancelledError):
                    future.result(timeout=5)
            cursor.cancel.assert_called_once()
            db.commit.assert_not_called()
            db.close.assert_called_once()
            self.assertFalse(handle.handles)


class AzureIndexCatalogTests(unittest.TestCase):
    def test_bulk_opens_once_per_db_and_excludes_unreachable_db(self):
        api = providers.Azure("tenant/sub", None, credential=Mock())
        targets = [dict(server="srv", name=name) for name in ("offline", "orders")]
        names = [("dbo","sales",index) for index in ("ix_A","ix_B")]
        with patch.object(api,"sql_connection") as connect:
            db = connect.return_value
            connect.side_effect = [ConnectionError("offline"), db]
            cursor = db.cursor.return_value
            cursor.fetchone.side_effect = [("orders",), (91,2,100,True),(5,), (91,3,100,True),(9,)]
            cursor.__iter__.return_value = [(5000,10.,85.)]
            findings = fleet.diagnose_indexes(api,targets,names,lambda _: None)
            self.assertEqual(["error","error","reorganize","reorganize"],[r.method() for r in findings])
            self.assertEqual(2,connect.call_count)
            self.assertTrue(db.autocommit)
            queries = [c.args[1:] for c in cursor.execute.call_args_list if c.args[0] == providers.INDEX_PHYSICAL]
            self.assertEqual([(91,2),(91,3)],queries)
            db.close.assert_called_once()

    def test_physical_diagnosis_only_queries_exact_index_and_weights_partitions(self):
        api = providers.Azure("tenant/sub", None, credential=Mock())
        target, names = {"name": "orders"}, ("dbo", "orders", "ix_amount")
        with patch.object(api, "sql_connection") as connect:
            cursor = connect.return_value.cursor.return_value
            cursor.fetchone.side_effect = [("orders",), (91, 2, 90, True), (12,)]
            cursor.__iter__.return_value = [(1000, 10., 85.), (3000, 30., 75.)]
            result = api.diagnose_index(target, names)
            self.assertEqual(providers.IndexDiagnosis(4000, 25., 77.5, 90, 12, True), result)
            cursor.execute.assert_called_with(providers.INDEX_PHYSICAL, 91, 2)
            self.assertEqual(names, cursor.execute.call_args_list[1].args[1:])
            for metadata in (None, (None, 2, 0, True), (91, None, 0, True)):
                cursor.reset_mock()
                cursor.fetchone.side_effect = [("orders",), metadata]
                with self.assertRaisesRegex(ValueError, "見つかりません"):
                    api.diagnose_index(target, names)
                self.assertEqual(2, cursor.execute.call_count)

    def test_index_advice_explains_deferral_and_maintenance_options(self):
        for values, label in (
            ((100, 85, 40, 0, 42, True), "今回は見送り"),
            ((5000, 31, 70, 100, None, True), "判断保留"),
            ((5000, 32, None, 100, 42, True), "判断保留"),
            ((5000, 4, 78, 80, 42, True), "今回は見送り"),
            ((5000, 18, 88, 100, 42, True), "再編成を推奨"),
            ((5000, 18, 88, 100, 42, False), "判断保留"),
            ((5000, 30, 85, 0, 42, True), "再構築を検討"),
        ):
            with self.subTest(values=values):
                advice, reason = providers.IndexDiagnosis(*values).advice()
                self.assertEqual(label, advice)
                self.assertTrue(reason)

    def test_index_lookup_checks_database_and_binds_names(self):
        api = providers.Azure("tenant/sub", None, credential=Mock())
        target = {"name":"orders"}
        names = ("sales", "daily.orders", "ix] amount")
        with patch.object(api,"sql_connection") as connect:
            db = connect.return_value
            cursor = db.cursor.return_value
            cursor.fetchone.return_value = ("orders",)
            cursor.__iter__.return_value = [names]
            self.assertEqual([names], api.list_indexes(target, names))
            query, *params = cursor.execute.call_args.args
            self.assertIn("sys.indexes", query)
            self.assertNotIn(names[2], query)
            self.assertEqual(names, tuple(params))
            db.commit.assert_not_called()
            cursor.reset_mock()
            cursor.fetchone.return_value = ("other",)
            with self.assertRaisesRegex(ValueError,"接続先"):
                api.list_indexes(target)
            self.assertEqual(1,cursor.execute.call_count)


class AzureMetricsTests(unittest.TestCase):
    def test_timespan_uses_utc_seconds_for_graph_and_preflight(self):
        api = providers.Azure("tenant/sub", None, credential=Mock())
        end = datetime(2026, 12, 4, 12, 36, 41, 566486, tzinfo=timezone.utc)
        with patch("providers.now", return_value=end), patch.object(api, "request") as request:
            request.return_value.json.return_value = {"value": []}
            for minutes, start, interval in (
                (10, "2026-12-04T12:26:41Z", "PT1M"),
                (60, "2026-12-04T11:36:41Z", "PT1M"),
                (1440, "2026-12-03T12:36:41Z", "PT1H"),
            ):
                with self.subTest(minutes=minutes):
                    api.metrics("/subscriptions/sub/resourceGroups/group", minutes)
                    query = parse_qs(urlsplit(request.call_args.args[0]).query)
                    self.assertEqual([start + "/2026-12-04T12:36:41Z"], query["timespan"])
                    self.assertEqual([interval], query["interval"])


class FleetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.db = fleet.store(self.directory)
        self.addCleanup(self.db.close)
        self.api = providers.Demo("demo", self.directory)
        self.items = self.api.inventory()
        self.ids = [r["id"] for r in self.items[1:4]]

    def plan(self, sql="SELECT count(*) AS orders FROM orders", ids=None, *extra):
        args = fleet.parser().parse_args(["plan","sql","--batch","2",*extra])
        args.id = ids or self.ids
        args.sql_text = sql
        return fleet.create(self.db,self.api,"demo",args,self.items)

    def token(self, plan):
        return fleet.phase(*fleet.load(self.db,plan,"demo"))[1]

    def run_phase(self, plan, token=None):
        fleet.run(self.db,self.api,"demo",self.directory,
                  SimpleNamespace(plan=plan,approve=token or self.token(plan)),lambda msg: None)

    def statuses(self, plan):
        return [r["status"] for r in fleet.load(self.db,plan,"demo")[2]]

    def test_1031_clientdbs_and_exact_empty_selection(self):
        args = fleet.parser().parse_args(["plan","sql","--tag","Role=ClientDB"])
        args.sql_text = "SELECT 1"
        plan = fleet.create(self.db,self.api,"demo",args,self.items)
        self.assertEqual(1031,len(self.statuses(plan)))
        args.id = ["/demo/missing"]
        with self.assertRaises(ValueError):
            fleet.create(self.db,self.api,"demo",args,self.items)
        args.id, args.tag = [], None
        with self.assertRaises(ValueError):
            fleet.create(self.db,self.api,"demo",args,self.items)

    def test_canary_approval_and_combined_results(self):
        plan = self.plan()
        token = self.token(plan)
        self.run_phase(plan)
        self.assertEqual(["done","pending","pending"],self.statuses(plan))
        with self.assertRaises(ValueError):
            self.run_phase(plan,token)
        self.run_phase(plan)
        self.assertIsNone(self.token(plan))
        path = self.directory / "data.jsonl"
        fleet.export(self.db,SimpleNamespace(plan=plan,csv=False,out=path),"demo")
        data = [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(self.ids,[r["resource_id"] for r in data])
        self.assertTrue(all(r["results"][0]["rows"] == [[2]] for r in data))

    def test_ddl_and_failure_stop(self):
        plan = self.plan("CREATE TABLE applied(id INTEGER PRIMARY KEY)")
        self.run_phase(plan)
        for state in self.statuses(plan)[1:]:
            self.assertEqual("pending",state)
        bad = self.plan("SELECT missing_column FROM orders")
        with self.assertRaises(sqlite3.OperationalError):
            self.run_phase(bad)
        self.assertEqual(["unknown","pending","pending"],self.statuses(bad))
        with self.assertRaisesRegex(ValueError,"結果未確認"):
            self.run_phase(plan)
        fleet.resolve(self.db,self.directory,bad,1,"not-applied","確認済み")
        self.assertIsNone(self.token(bad))
        self.run_phase(plan)

    def test_worker_crash_cannot_replay(self):
        plan = self.plan()
        with self.db:
            self.db.execute("UPDATE tasks SET status='running' WHERE n=1 AND plan=?",(plan,))
        self.assertIsNone(self.token(plan))
        another = self.plan()
        with self.assertRaisesRegex(ValueError,"結果未確認"):
            self.run_phase(another)

    def test_preflight_blocks_high_missing_stale_and_changed(self):
        plan = self.plan()
        for values in ([],[dict(metric=k,time=providers.now().isoformat(),maximum=90) for k in providers.METRICS],
                       [dict(metric=k,time=(providers.now()-timedelta(minutes=10)).isoformat(),maximum=10)
                        for k in providers.METRICS]):
            with patch.object(self.api,"metrics",return_value=values),self.assertRaises(ValueError):
                self.run_phase(plan)
            self.assertEqual("pending",self.statuses(plan)[0])
        with patch.object(self.api,"get",return_value={**self.items[1],"uid":"recreated"}),self.assertRaises(ValueError):
            self.run_phase(plan)

    def test_pool_load_and_stop_during_preflight(self):
        plan = self.plan()
        actual_metrics = self.api.metrics
        def metrics(rid, minutes):
            if rid == self.api.pool:
                with closing(sqlite3.connect(self.directory / "jobs.sqlite")) as other, other:
                    other.execute("UPDATE plans SET stop=1 WHERE id=?",(plan,))
            return actual_metrics(rid,minutes)
        with patch.object(self.api,"metrics",metrics),self.assertRaisesRegex(ValueError,"停止"):
            self.run_phase(plan)
        self.assertTrue(all(r == "pending" for r in self.statuses(plan)))

    def test_parallel_pool_isolation_global_limit_and_results(self):
        # Two pools with the same short name on different servers, and two standalone DBs.
        catalog = [dict(r) for r in self.items[1:14]]
        for i, target in enumerate(catalog[1:]):
            if i % 4 == 0:
                target["pool"] = self.api.pool.upper() if i == 4 else self.api.pool
            elif i % 4 == 1:
                target["pool"] = self.api.pool.replace("/east/", "/west/")
            else:
                target["pool"] = ""
        args = fleet.parser().parse_args(["plan","sql","--parallel","4","--batch","20","--tag","Role=ClientDB"])
        args.sql_text = "SELECT 1"
        plan = fleet.create(self.db,self.api,"demo",args,catalog)
        active = set()
        seen = []
        peak = 0
        gate = threading.Barrier(4,timeout=8)
        lock = threading.Lock()
        def execute(target, spec):
            nonlocal peak
            key = fleet.resource_group_key(target)
            with lock:
                self.assertNotIn(key,active)
                active.add(key)
                seen.append(target["id"])
                peak = max(peak,len(active))
                first_four = len(seen) <= 4
            if first_four:
                gate.wait()
            with lock:
                active.remove(key)
            return [target["id"]]
        with patch.object(self.api,"get",side_effect=lambda t:t):
            self.run_phase(plan)
            self.assertEqual(["done"]+["pending"]*12,self.statuses(plan))
            with patch.object(self.api,"execute",execute):
                self.run_phase(plan)
        self.assertEqual(4,peak)
        self.assertEqual(12,len(set(seen)))
        for r in self.db.execute("SELECT target,result FROM tasks WHERE plan=? AND n>1",(plan,)):
            self.assertEqual(json.loads(r["result"]),[json.loads(r["target"])["id"]])

    def test_ten_pools_and_one_hundred_standalone_databases(self):
        catalog = [dict(row) for row in self.items[1:122]]
        for i, target in enumerate(catalog):
            # After the canary, two targets in each of 10 pools and 100 standalone targets.
            target["pool"] = f"{self.api.pool}-{i % 10}" if i <= 20 else ""
        args = fleet.parser().parse_args(["plan", "sql", "--batch", "128", "--parallel", "128",
                                          "--tag", "Role=ClientDB"])
        args.sql_text = "SELECT count(*) FROM orders"
        plan = fleet.create(self.db, self.api, "demo", args, catalog)
        gate = threading.Barrier(110, timeout=30)
        lock = threading.Lock()
        started = 0
        execute = self.api.execute

        def synchronized_execute(target, spec):
            nonlocal started
            with lock:
                started += 1
                first_wave = started <= 110
            if first_wave:
                gate.wait()
            return execute(target, spec)

        with patch.object(self.api, "get", side_effect=lambda target: target):
            self.run_phase(plan)
            self.assertEqual(["done"] + ["pending"] * 120, self.statuses(plan))
            with patch.object(self.api, "execute", synchronized_execute):
                self.run_phase(plan)
        active = set()
        peak = 0
        targets = {r["n"]: json.loads(r["target"]) for r in fleet.load(self.db, plan, "demo")[2]}
        for n, event in self.db.execute("""SELECT n,event FROM events WHERE plan=?
                AND event IN ('started','done') ORDER BY rowid""", (plan,)):
            group = fleet.resource_group_key(targets[n])
            if event == "started":
                self.assertNotIn(group, active)
                active.add(group)
                peak = max(peak, len(active))
            else:
                active.remove(group)
        self.assertEqual(110, peak)
        self.assertFalse(active)
        self.assertEqual(["done"] * 121, self.statuses(plan))
        for (result,) in self.db.execute("SELECT result FROM tasks WHERE plan=?", (plan,)):
            self.assertEqual([[2]], json.loads(result)[0]["rows"])

    def test_parallel_failures_drain_but_do_not_start_waiting_targets(self):
        ids = [r["id"] for r in self.items[3:25:3]]
        plan = self.plan("SELECT 1",ids,"--batch","4","--parallel","2")
        self.run_phase(plan)
        gate = threading.Barrier(2,timeout=8)
        def execute(target,spec):
            gate.wait()
            if target["id"] == ids[1]:
                raise ConnectionError("切断")
            with closing(sqlite3.connect(self.directory / "jobs.sqlite")) as reader:
                deadline = time.monotonic()+5
                while reader.execute("SELECT status FROM tasks WHERE plan=? AND n=2",(plan,)).fetchone()[0] != "unknown":
                    if time.monotonic() >= deadline:
                        self.fail("失敗を記録できませんでした")
                    time.sleep(.01)
            return [42]
        with patch.object(self.api,"execute",execute), self.assertRaises(ConnectionError):
            self.run_phase(plan)
        self.assertEqual(["done","unknown","done"]+["pending"]*5,self.statuses(plan))
        self.assertIsNone(self.token(plan))

    def test_parallel_batch_retry_covers_exact_remaining_members(self):
        plan = self.plan("SELECT 1",[r["id"] for r in self.items[1:8]],"--batch","4")
        self.run_phase(plan)
        original = self.token(plan)
        with self.db:
            self.db.execute("UPDATE tasks SET status='done' WHERE plan=? AND n=3",(plan,))
        batch,token = fleet.phase(*fleet.load(self.db,plan,"demo"))
        self.assertEqual([2,4,5],[r["n"] for r in batch])
        self.assertNotEqual(original,token)
        with self.assertRaises(ValueError):
            self.run_phase(plan,original)

    def test_preflight_failure_blocks_peer_waiting_to_claim(self):
        ids = [r["id"] for r in self.items[3:22:3]]
        plan = self.plan("SELECT 1",ids,"--batch","5","--parallel","2")
        self.run_phase(plan)
        gate = threading.Barrier(2,timeout=8)
        def check(api,target,spec):
            gate.wait()
            if target["id"] == ids[1]:
                raise ValueError("高負荷")
            with closing(sqlite3.connect(self.directory / "jobs.sqlite")) as reader:
                deadline = time.monotonic()+5
                while not reader.execute("SELECT 1 FROM events WHERE plan=? AND event='preflight-blocked'",
                                         (plan,)).fetchone():
                    if time.monotonic() >= deadline:
                        self.fail("負荷検査の保留を記録できませんでした")
                    time.sleep(.01)
        with patch("fleet.preflight",check),patch.object(self.api,"execute") as execute:
            with self.assertRaisesRegex(ValueError,"高負荷"):
                self.run_phase(plan)
            execute.assert_not_called()
        self.assertEqual(["done"]+["pending"]*6,self.statuses(plan))

    def test_stop_drains_two_running_databases(self):
        ids = [r["id"] for r in self.items[3:22:3]]
        plan = self.plan("SELECT 1",ids,"--batch","5","--parallel","2")
        self.run_phase(plan)
        gate = threading.Barrier(2,timeout=8)
        def execute(target,spec):
            gate.wait()
            if target["id"] == ids[1]:
                with closing(sqlite3.connect(self.directory / "jobs.sqlite")) as other,other:
                    other.execute("UPDATE plans SET stop=1 WHERE id=?",(plan,))
            gate.wait()
            return [{"affected":1}]
        with patch.object(self.api,"execute",execute),self.assertRaisesRegex(ValueError,"停止"):
            self.run_phase(plan)
        self.assertEqual(["done"]*3+["pending"]*4,self.statuses(plan))

    def test_old_plan_remains_serial(self):
        plan = self.plan()
        p,spec,rows = fleet.load(self.db,plan,"demo")
        del spec["parallel"]
        digest = fleet.signature("demo",spec,[json.loads(r["target"]) for r in rows])
        with self.db:
            self.db.execute("UPDATE plans SET spec=?,digest=? WHERE id=?",(fleet.encode(spec),digest,plan))
        with patch("fleet.ThreadPoolExecutor",wraps=fleet.ThreadPoolExecutor) as executor:
            self.run_phase(plan)
            self.run_phase(plan)
            self.assertTrue(all(call.kwargs["max_workers"] == 1 for call in executor.call_args_list))

    def test_tamper_lock_and_expiry(self):
        plan = self.plan()
        with fleet.writer(self.directory),self.assertRaises(ValueError):
            self.run_phase(plan)
        with self.db:
            self.db.execute("UPDATE plans SET spec=replace(spec,'SELECT','DELETE') WHERE id=?",(plan,))
        with self.assertRaisesRegex(ValueError,"ハッシュ"):
            self.run_phase(plan)
        with self.db:
            self.db.execute("UPDATE plans SET expires='2000' WHERE id=?",(plan,))
        self.assertIsNone(self.token(plan))

    def test_index_and_scale(self):
        args = fleet.parser().parse_args(["plan","index","--id",self.ids[0],"--schema","dbo",
                                          "--table","orders","--index","ix_orders_amount"])
        self.run_phase(fleet.create(self.db,self.api,"demo",args,self.items))
        args = fleet.parser().parse_args(["plan","scale","--id",self.api.pool,"--sku","GP_Gen5","--capacity","4"])
        plan = fleet.create(self.db,self.api,"demo",args,self.items)
        with patch.object(self.api,"members",return_value=[]),self.assertRaisesRegex(ValueError,"所属"):
            self.run_phase(plan)
        self.run_phase(plan)
        self.assertEqual(4,self.api.get(self.items[0])["sku"]["capacity"])
        args.id = [self.ids[0]]
        with self.assertRaises(ValueError):
            fleet.create(self.db,self.api,"demo",args,self.items)

    def test_reorganize_plan_checks_page_locks_then_runs_chosen_method(self):
        args = fleet.parser().parse_args(["plan","index","--id",self.ids[0],"--schema","dbo",
                                          "--table","orders","--index","ix_orders_amount","--index-method","reorganize"])
        plan = fleet.create(self.db,self.api,"demo",args,self.items)
        spec = fleet.load(self.db,plan,"demo")[1]
        self.assertEqual("ALTER INDEX [ix_orders_amount] ON [dbo].[orders] REORGANIZE", spec["sql"])
        with patch.object(self.api, "list_indexes", return_value=[]) as lookup:
            with self.assertRaisesRegex(ValueError, "ページロック"):
                self.run_phase(plan)
            self.assertTrue(lookup.call_args.kwargs["require_page_locks"])
        self.assertEqual(["pending"], self.statuses(plan))
        self.run_phase(plan)
        task = fleet.load(self.db,plan,"demo")[2][0]
        self.assertEqual("done",task["status"])
        result = self.db.execute("SELECT result FROM tasks WHERE plan=?", (plan,)).fetchone()[0]
        self.assertIn("模擬実行",json.loads(result)[0]["demo"])

    def test_mixed_diagnoses_keep_db_index_and_method_bound_through_execution(self):
        targets = self.items[1:4]
        names = [("dbo","orders","ix_orders_amount"),("dbo","orders","ix_orders_amount_id")]
        outcomes = [providers.IndexDiagnosis(8000,40,65,100,17,True),
                    providers.IndexDiagnosis(50,40,65,100,17,True),
                    providers.IndexDiagnosis(8000,16,91,100,8,True),
                    ValueError("missing"), providers.IndexDiagnosis(8000,40,65,100,None,True),
                    providers.IndexDiagnosis(8000,40,65,100,17,True)]
        with patch.object(self.api,"diagnose_index",side_effect=outcomes):
            findings = fleet.diagnose_indexes(self.api,targets,names,lambda _:None)
        self.assertEqual(["rebuild","skip","reorganize","error","defer","rebuild"],[r.method() for r in findings])
        args = fleet.parser().parse_args(["plan","index"])
        args.id = [r["id"] for r in targets]
        args.canary = args.id[0]
        args.index_findings = findings
        with self.assertRaisesRegex(ValueError,"保守候補"):
            fleet.create(self.db,self.api,"demo",args,self.items)
        args.index_findings = [findings[i] for i in (0,2,5)]
        plan = fleet.create(self.db,self.api,"demo",args,self.items)
        with patch.object(self.api,"execute",wraps=self.api.execute) as execute:
            self.run_phase(plan)
            self.assertEqual(["done","pending","pending"],self.statuses(plan))
            self.run_phase(plan)
        actual = [(c.args[0]["id"], c.args[1]["index"], c.args[1]["index_method"]) for c in execute.call_args_list]
        self.assertCountEqual([(targets[0]["id"],names[0][2],"rebuild"),(targets[1]["id"],names[0][2],"reorganize"),
                               (targets[2]["id"],names[1][2],"rebuild")],actual)
        self.assertEqual(["done"]*3,self.statuses(plan))
        args.plan, args.out, args.csv = plan, self.directory/"results.jsonl", False
        fleet.export(self.db,args,"demo")
        self.assertEqual(3,len([json.loads(row)["index_work"]["diagnosis"] for row in args.out.read_text(encoding="utf-8").splitlines()]))

    def test_cancel_bulk_diagnosis_stops_before_next_index(self):
        cancel = threading.Event()
        value = providers.read_cancel.set(cancel)
        self.addCleanup(providers.read_cancel.reset,value)
        def diagnose(*args):
            cancel.set()
            return providers.IndexDiagnosis(100,5,95,100,0,True)
        with patch.object(self.api,"diagnose_index",side_effect=diagnose) as run:
            with self.assertRaises(fleet.CancelledError):
                fleet.diagnose_indexes(self.api,self.items[1:3],[("dbo","orders","ix")],lambda _:None)
            self.assertEqual(1,run.call_count)

    def test_result_truncation_and_precondition(self):
        with closing(sqlite3.connect(":memory:")) as db:
            cursor = db.execute("WITH RECURSIVE n(x) AS (SELECT 0 UNION ALL SELECT x+1 FROM n WHERE x<1200) SELECT x FROM n")
            result = providers.results(cursor)[0]
            self.assertEqual(1000,len(result["rows"]))
            self.assertTrue(result["truncated"])
            with self.assertRaises(ValueError):
                providers.validate_check(db.execute("SELECT 1 UNION ALL SELECT 1"))

    def test_arm_paging_and_untrusted_pagination(self):
        api = object.__new__(providers.Azure)
        pages = [{"value":[1],"nextLink":"https://management.azure.com/page2"},{"value":[2]}]
        with patch.object(api,"request",side_effect=[Mock(json=lambda p=p:p) for p in pages]):
            self.assertEqual([1,2],list(api.listing("/path")))
        with self.assertRaises(ValueError):
            api.request("https://untrusted.example/")

    def test_arm_async_acceptance_is_not_completion(self):
        api = object.__new__(providers.Azure)
        target = self.items[0]
        sku = {"name":"GP_Gen5","capacity":4}
        accepted = Mock(status_code=202,headers={"Azure-AsyncOperation":"https://management.azure.com/ops/1"})
        running = Mock(status_code=200,headers={},content=b"1",json=lambda:{"status":"InProgress"})
        complete = Mock(status_code=200,headers={},content=b"1",json=lambda:{"status":"Succeeded"})
        with patch.object(api,"request",side_effect=[accepted,running,complete]) as req, \
             patch.object(api,"get",return_value={**target,"sku":sku}),patch("providers.time.sleep"):
            self.assertEqual([{"sku":sku}],api.scale(target,{"sku":sku}))
            self.assertEqual(3,req.call_count)


if __name__ == "__main__":
    unittest.main()
