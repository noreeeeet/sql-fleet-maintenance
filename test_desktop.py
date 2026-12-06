"""Exercise the desktop workflow against a separate local demo store."""
import gc
import tempfile
import sqlite3
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

import fleet
from desktop import Console, IndexPicker, create_root, pixels
from providers import Subscription


def widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets(child)


def press(parent, label):
    next(w for w in widgets(parent) if isinstance(w,ttk.Button) and w.cget("text")==label).invoke()


def close_test_window(root):
    for timer in root.tk.splitlist(root.tk.call("after", "info")):
        root.after_cancel(timer)
    root.destroy()


class DesktopTest(unittest.TestCase):
    def setUp(self):
        # Finalize the previous test's Tk interpreter on its owning thread.
        gc.collect()
        self.addCleanup(gc.collect)

    def test_demo_requires_connection_on_each_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for first_launch in (True, False):
                root = create_root()
                root.withdraw()
                with patch("desktop.Demo") as demo, patch("desktop.Azure") as azure:
                    app = Console(root, directory)
                    app.connect_button.invoke()
                    root.grab_current().destroy()
                    app.reload_button.invoke()
                    demo.assert_not_called()
                    azure.assert_not_called()
                try:
                    self.assertIsNone(app.api)
                    self.assertIsNone(app.scope)
                    self.assertEqual("未接続",app.context.get())
                    self.assertEqual("接続",app.connect_button["text"])
                    self.assertFalse(app.tabs.winfo_manager())
                    self.assertFalse(app.resources.get_children())
                    self.assertFalse(app.jobs.get_children())
                    self.assertTrue(app.plan_button.instate(["disabled"]))
                    self.assertTrue(app.reload_button.instate(["disabled"]))
                    self.assertEqual(not first_launch,(directory / "demo").exists())
                    app.connect_button.invoke()
                    press(root.grab_current(),"デモに接続")
                    self.assertEqual("demo",app.scope)
                    self.assertEqual("pack",app.tabs.winfo_manager())
                    self.assertEqual("接続先を変更",app.connect_button["text"])
                    self.assertFalse(app.reload_button.instate(["disabled"]))
                    self.assertEqual(1033,len(app.resources.get_children()))
                    if first_launch:
                        args = fleet.parser().parse_args(["plan","sql","--id",app.catalog[1]["id"]])
                        args.sql_text = "SELECT 1"
                        plan = fleet.create(app.db,app.api,app.scope,args,app.catalog)
                    else:
                        self.assertEqual((plan,),app.jobs.get_children())
                finally:
                    app.db.close()
                    close_test_window(root)

    def test_pick_index_then_stop_before_db_missing_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.withdraw()
            app = Console(root, Path(tmp))
            app.connect_demo()
            try:
                first, second = app.catalog[1:3]
                path = app.api.directory / (first["uid"] + ".sqlite")
                db = sqlite3.connect(path)
                db.executescript('CREATE TABLE "sales.v2"(id INT); CREATE INDEX "ix] special" ON "sales.v2"(id);')
                db.close()
                app.resources.selection_set([first["id"], second["id"]])
                app.add_targets()
                app.editor()
                win = next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
                picker = next(w for w in widgets(win) if isinstance(w,IndexPicker))
                tabs = next(w for w in widgets(win) if isinstance(w,ttk.Notebook))
                save = next(w for w in widgets(win) if isinstance(w,ttk.Button) and w["text"]=="計画を保存して確認")
                method = next(w for w in widgets(win) if isinstance(w,ttk.Combobox) and "再構築（REBUILD）" in w["values"])
                tabs.select(1)
                self.wait_for(root,lambda: bool(picker.rows))
                self.assertTrue(save.instate(["disabled"]))
                picker.view.selection_set(picker.view.get_children()[0])
                root.update()
                self.assertTrue(save.instate(["disabled"]))
                with patch.object(app.api, "diagnose_index", wraps=app.api.diagnose_index) as diagnose, \
                     patch("desktop.messagebox.askyesno", return_value=False) as confirm:
                    press(win, "選択した1件を診断…")
                    diagnose.assert_not_called()
                    self.assertIn(first["name"], confirm.call_args.args[1])
                    self.assertIn("SAMPLED", confirm.call_args.args[1])
                    self.assertEqual("no", confirm.call_args.kwargs["default"])
                    confirm.return_value = True
                    press(win, "選択した1件を診断…")
                    self.wait_for(root, lambda: picker.last_diagnosis is not None)
                    for button_text in ("計画に戻る", "診断結果", "計画に戻る"):
                        if button_text == "計画に戻る":
                            result = next(w for w in win.winfo_children() if isinstance(w,tk.Toplevel))
                            self.assertTrue(any(w["text"] == "再編成を推奨" for w in widgets(result) if isinstance(w,ttk.Label)))
                        press(win, button_text)
                    diagnose.assert_called_once_with(first, picker.selection())
                    self.assertTrue(save.instate(["disabled"]))
                method.set("再編成（REORGANIZE）")
                self.assertFalse(save.instate(["disabled"]))
                picker.canary.set(second["id"])
                self.wait_for(root,lambda: not app.busy)
                self.assertEqual([("dbo","orders",name) for name in ("ix_orders_amount","ix_orders_amount_id")],picker.rows)
                self.assertTrue(save.instate(["disabled"]))
                picker.canary.set(first["id"])
                self.wait_for(root,lambda: not app.busy)
                picker.search.set("SPECIAL")
                self.assertEqual(1,len(picker.view.get_children()))
                picker.view.selection_set(picker.view.get_children()[0])
                root.update()
                self.assertEqual("見送り（診断のみ）", method.get())
                method.set("再構築（REBUILD）")
                save.invoke()
                plan = app.jobs.selection()[0]
                p,spec,rows = fleet.load(app.db,plan,app.scope)
                self.assertIn("[ix]] special] ON [dbo].[sales.v2]",spec["sql"])
                args = fleet.parser().parse_args(["run",plan,"--approve",fleet.phase(p,spec,rows)[1]])
                fleet.run(app.db,app.api,app.scope,app.directory,args,lambda _: None)
                args.approve = fleet.phase(*fleet.load(app.db,plan,app.scope))[1]
                with self.assertRaisesRegex(ValueError, "再構築対象"):
                    fleet.run(app.db,app.api,app.scope,app.directory,args,lambda _: None)
                self.assertEqual(["done","pending"],[r["status"] for r in fleet.load(app.db,plan,app.scope)[2]])
            finally:
                app.db.close()
                close_test_window(root)

    def test_bulk_review_requires_consent_and_plans_only_selected_methods(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.withdraw()
            app = Console(root, Path(tmp))
            app.connect_demo()
            try:
                app.resources.selection_set([r["id"] for r in app.catalog[1:3]])
                app.add_targets()
                app.editor()
                editor = root.grab_current()
                picker = next(w for w in widgets(editor) if isinstance(w,IndexPicker))
                next(w for w in widgets(editor) if isinstance(w,ttk.Notebook)).select(1)
                self.wait_for(root,lambda: len(picker.rows) == 2)
                picker.view.selection_set(picker.view.get_children())
                root.update()
                with patch.object(app.api,"diagnose_index",wraps=app.api.diagnose_index) as diagnose:
                    press(editor,"選択済みDBで一括診断…")
                    preview = root.grab_current()
                    self.assertIn("負荷",preview.title())
                    press(preview,"戻る")
                    diagnose.assert_not_called()
                    press(editor,"選択済みDBで一括診断…")
                    press(root.grab_current(),"診断SQLを実行")
                    self.wait_for(root,lambda: not app.busy)
                    self.assertEqual(4,diagnose.call_count)
                    result = root.grab_current()
                    self.assertEqual("一括診断の結果",result.title())
                    save = next(w for w in widgets(result) if isinstance(w,ttk.Button) and w["text"]=="選んだ対象で計画を保存して確認")
                    self.assertTrue(save.instate(["disabled"]))
                    press(result,"再構築候補を追加（2）")
                    save.invoke()
                    plan = app.jobs.selection()[0]
                    _,spec,rows = fleet.load(app.db,plan,app.scope)
                    self.assertTrue(spec["diagnosed_indexes"])
                    self.assertEqual(["pending"]*2,[r["status"] for r in rows])
                    import json
                    self.assertTrue(all(json.loads(r["target"])["index_work"]["index_method"]=="rebuild" for r in rows))
            finally:
                app.db.close()
                close_test_window(root)

    def test_detail_controls_follow_blockers_expiry_and_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.withdraw()
            app = Console(root, Path(tmp))
            app.connect_demo()
            try:
                args = fleet.parser().parse_args(["plan","sql"])
                args.id = [app.catalog[1]["id"]]
                args.sql_text = "SELECT 1"
                plan, other = [fleet.create(app.db,app.api,app.scope,args,app.catalog) for _ in range(2)]
                app.details(plan)
                win = next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
                buttons = {w["text"]: w for w in widgets(win) if isinstance(w,ttk.Button)}
                run = buttons["内容を確認して実行"]
                tabs = next(w for w in widgets(win) if isinstance(w,ttk.Notebook))
                self.assertFalse(run.instate(["disabled"]))
                self.assertEqual("disabled",str(tabs.tab(2,"state")))
                self.assertTrue(buttons["前へ"].instate(["disabled"]))
                with sqlite3.connect(app.directory / "jobs.sqlite") as db:
                    db.execute("UPDATE tasks SET status='unknown' WHERE plan=?", (other,))
                    db.commit()
                    self.wait_for(root, lambda: run.instate(["disabled"]))
                    self.assertTrue(any(other in w["text"] for w in widgets(win) if isinstance(w,ttk.Label)))
                    db.execute("UPDATE tasks SET status='verified-not-applied' WHERE plan=?", (other,))
                    db.commit()
                    self.wait_for(root, lambda: not run.instate(["disabled"]))
                    from datetime import timedelta
                    db.execute("UPDATE plans SET expires=? WHERE id=?", ((fleet.now()+timedelta(seconds=1)).isoformat(),plan))
                    db.commit()
                    self.wait_for(root, lambda: run.instate(["disabled"]))
                    self.assertTrue(any("有効期限" in w["text"] for w in widgets(win) if isinstance(w,ttk.Label)))
                    db.execute("UPDATE tasks SET status='done', result='[]' WHERE plan=?", (plan,))
                    db.commit()
                    self.wait_for(root, lambda: str(tabs.tab(2,"state"))=="normal")
                db.close()
                self.assertTrue(run.instate(["disabled"]))
                self.assertFalse(buttons["CSV 保存"].instate(["disabled"]))
            finally:
                app.db.close()
                close_test_window(root)

    def test_inventory_and_editor_explain_inactive_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.withdraw()
            app = Console(root, Path(tmp))
            app.connect_demo()
            try:
                self.assertTrue(app.open_button.instate(["disabled"]))
                self.assertTrue(app.graph_button.instate(["disabled"]))
                style = ttk.Style(root)
                self.assertNotEqual(style.lookup("Accent.TButton","background",("disabled","active")),
                                    style.lookup("Accent.TButton","background",("active",)))
                self.assertNotEqual(style.lookup("TNotebook.Tab","background",("disabled","active")),
                                    style.lookup("TNotebook.Tab","background",("active",)))
                app.resources.selection_set(app.catalog[3]["id"])
                root.update()
                self.assertFalse(app.graph_button.instate(["disabled"]))
                app.add_targets()
                app.editor()
                win = next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
                tabs = next(w for w in widgets(win) if isinstance(w,ttk.Notebook))
                save = next(w for w in widgets(win) if isinstance(w,ttk.Button) and w["text"]=="計画を保存して確認")
                tabs.select(2)
                root.update()
                self.assertTrue(save.instate(["disabled"]))
                self.assertTrue(any("現在と同じ設定" in w["text"] for w in widgets(win) if isinstance(w,ttk.Label)))
                tabs.select(0)
                root.update()
                self.assertFalse(save.instate(["disabled"]))
                sql = next(w for w in widgets(win) if isinstance(w,tk.Text))
                sql.delete("1.0","end")
                root.update()
                self.assertTrue(save.instate(["disabled"]))
                sql.insert("1.0","SELECT 1")
                root.update()
                self.assertFalse(save.instate(["disabled"]))
            finally:
                app.db.close()
                close_test_window(root)

    def test_cancel_fetch_discards_late_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.withdraw()
            app = Console(root, Path(tmp))
            release = threading.Event()
            received = []
            try:
                app.start("台帳を取得しています", lambda: release.wait(5), received.append, cancellable_read=True)
                press(root, "取得を中止")
                self.assertIn("中止受付済み", app.activity_text.get())
                release.set()
                self.wait_for(root, lambda: not app.busy)
                self.assertFalse(received)
                self.assertFalse(app.activity_panels)
                self.assertIn("中止", app.status.get())
            finally:
                release.set()
                app.db.close()
                close_test_window(root)

    def wait_for(self, root, predicate):
        deadline = time.monotonic() + 10
        while not predicate() and time.monotonic() < deadline:
            root.update()
            time.sleep(.01)
        self.assertTrue(predicate())

    def test_interrupt_running_sql_then_record_observed_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.withdraw()
            app = Console(root, Path(tmp))
            app.connect_demo()
            try:
                args = fleet.parser().parse_args(["plan","sql"])
                first, second = app.catalog[1:3]
                args.id = [first["id"], second["id"]]
                args.sql_text = ("UPDATE orders SET amount = (WITH RECURSIVE seq(x) AS "
                                 "(VALUES(1) UNION ALL SELECT x+1 FROM seq WHERE x<20000000) SELECT SUM(x) FROM seq)")
                plan = fleet.create(app.db,app.api,app.scope,args,app.catalog)
                app.details(plan)
                win = next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
                with patch("desktop.messagebox.askyesno",return_value=True), patch("desktop.messagebox.showinfo"):
                    press(win,"内容を確認して実行")
                    self.wait_for(root, lambda: bool(app.sql_cancel and app.sql_cancel.handles))
                    app.update_activity()
                    self.assertIn("実行中 1 件", app.activity_text.get())
                    press(win,"実行中のSQLも中断")
                    self.wait_for(root, lambda: not app.busy)
                rows = fleet.load(app.db,plan,app.scope)[2]
                self.assertEqual(["unknown","pending"], [r["status"] for r in rows])
                with sqlite3.connect(app.api.directory / (first["uid"] + ".sqlite")) as db:
                    self.assertEqual(2000, db.execute("SELECT sum(amount) FROM orders").fetchone()[0])
                db.close()
                root.update()
                press(win,"確認結果を記録")
                form = next(w for w in win.winfo_children() if isinstance(w,tk.Toplevel))
                save = next(w for w in widgets(form) if isinstance(w,ttk.Button) and w["text"]=="確認結果を保存")
                self.assertTrue(save.instate(["disabled"]))
                next(w for w in widgets(form) if isinstance(w,ttk.Radiobutton) and w["text"]=="適用されていない").invoke()
                next(w for w in widgets(form) if isinstance(w,ttk.Entry)).insert(0, "注文金額の合計が変更前と一致")
                save.invoke()
                p,_,rows = fleet.load(app.db,plan,app.scope)
                self.assertEqual(1,p["stop"])
                self.assertEqual(["verified-not-applied","pending"], [r["status"] for r in rows])
                self.assertIn("確認記録済み", app.jobs.set(plan,4))
            finally:
                app.db.close()
                close_test_window(root)

    def test_inventory_sort_and_server_filter_keep_only_visible_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.withdraw()
            app = Console(root, Path(tmp))
            app.connect_demo()
            try:
                sample = app.catalog[1]
                def resource(server, name, capacity):
                    return dict(sample, server=server, name=name, pool="", id=f"/servers/{server}/databases/{name}",
                                sku={"name": "sku", "capacity": capacity})
                small = resource("east", "orders", 2)
                large = resource("east", "archive", 100)
                other = resource("east-2", "orders", 10)
                records = [large, other, small]
                app.install("demo", app.api, records)
                view = app.resources
                def click(column):
                    root.tk.call(view.heading(column, "command"))
                def choose(server):
                    app.server_filter.set(server)
                    app.server_filter.event_generate("<<ComboboxSelected>>")

                self.assertEqual(("すべてのサーバー", "east", "east-2"), app.server_filter["values"])
                view.selection_set([small["id"], other["id"]])
                click(5)
                self.assertEqual((small["id"], other["id"], large["id"]), view.get_children())
                self.assertEqual({small["id"], other["id"]}, set(view.selection()))
                click(5)
                self.assertEqual((large["id"], other["id"], small["id"]), view.get_children())
                self.assertEqual("容量 ▼", view.heading(5, "text"))
                choose("east")
                self.assertEqual((large["id"], small["id"]), view.get_children())
                self.assertEqual((small["id"],), view.selection())
                press(root, "表示中を全選択")
                self.assertEqual({small["id"], large["id"]}, set(view.selection()))
                app.search.set("orders")
                app.tag.set("Role=ClientDB")
                app.kind.set("単体 DB")
                self.assertEqual((small["id"],), view.selection())
                choose("すべてのサーバー")
                self.assertEqual((other["id"], small["id"]), view.get_children())
                self.assertEqual((small["id"],), view.selection())
                app.add_targets()
                self.assertEqual((small["id"],), app.targets.get_children())
                self.assertEqual((other["id"],), view.get_children())
                view.selection_set(other["id"])
                app.add_targets()
                self.assertEqual((small["id"], other["id"]), app.targets.get_children())
                choose("east")
                app.targets.selection_set(small["id"])
                app.remove_targets()
                self.assertEqual((small["id"],), view.get_children())
                app.search.set("")
                click(0)
                self.assertEqual("リソース名 ▲", view.heading(0, "text"))
                self.assertEqual("容量", view.heading(5, "text"))
                app.install("demo", app.api, records)
                self.assertEqual("east", app.server_filter.get())
                self.assertEqual((large["id"], small["id"]), view.get_children())
                self.assertFalse(view.selection())
                self.assertEqual((other["id"],), app.targets.get_children())
                app.install("demo", app.api, [dict(other, uid="new-db")])
                self.assertEqual("すべてのサーバー", app.server_filter.get())
                self.assertEqual((other["id"],), view.get_children())
                self.assertFalse(app.targets.get_children())
            finally:
                app.db.close()
                close_test_window(root)

    def test_resource_adjustment_selection_and_impact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.withdraw()
            app = Console(root, Path(tmp))
            app.connect_demo()
            try:
                pool, pooled = app.catalog[:2]
                pooled["sku"] = {"name": "ElasticPool", "capacity": 0}
                second_pool = dict(pool, id=pool["id"] + "2", name="shared2")
                standalone = app.catalog[3]
                app.install(app.scope, app.api, [pool, pooled, second_pool, standalone])
                self.assertEqual("プール共有", app.resources.set(pooled["id"], 5))
                app.sort_resources(5)
                def move(*resources):
                    app.resources.selection_set([r["id"] for r in resources])
                    app.add_targets()
                def open_editor():
                    app.editor()
                    win = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
                    tabs = next(w for w in widgets(win) if isinstance(w, ttk.Notebook))
                    return win, tabs
                move(pooled)
                win, tabs = open_editor()
                self.assertEqual("disabled", str(tabs.tab(2, "state")))
                win.destroy()
                move(pool, second_pool)
                self.assertTrue(app.plan_button.instate(["disabled"]))
                with self.assertRaisesRegex(ValueError, "プール1件"):
                    app.editor()
                app.targets.selection_set([pooled["id"], second_pool["id"]])
                app.remove_targets()
                win, tabs = open_editor()
                self.assertEqual(2, tabs.index("current"))
                self.assertEqual("disabled", str(tabs.tab(0, "state")))
                self.assertEqual("disabled", str(tabs.tab(1, "state")))
                scale = root.nametowidget(tabs.tabs()[2])
                labels = [w.cget("text") for w in widgets(scale) if isinstance(w, ttk.Label)]
                self.assertTrue(any("所属DBは 1 件" in label for label in labels))
                capacity = list(w for w in widgets(scale) if isinstance(w, ttk.Entry))[-1]
                capacity.delete(0, "end")
                capacity.insert(0, "4")
                press(win, "計画を保存して確認")
                details = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
                with patch("desktop.messagebox.askyesno", return_value=False) as confirm:
                    press(details, "内容を確認して実行")
                    msg = confirm.call_args.args[1]
                    self.assertIn(pool["id"], msg)
                    self.assertIn("2 → 4", msg)
                    self.assertIn("所属DB 1 件", msg)
                details.destroy()
                app.targets.selection_set(pool["id"])
                app.remove_targets()
                move(standalone)
                win, tabs = open_editor()
                self.assertEqual("normal", str(tabs.tab(2, "state")))
                win.destroy()
                move(pooled)
                win, tabs = open_editor()
                self.assertEqual("disabled", str(tabs.tab(2, "state")))
                win.destroy()
            finally:
                app.db.close()
                close_test_window(root)

    def test_login_with_blank_fields_and_subscription_choice(self):
        tenant = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        first = Subscription("Sales",tenant,"bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb","user")
        second = Subscription("Sales",tenant,"cccccccc-cccc-cccc-cccc-cccccccccccc","user")
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.withdraw()
            app = Console(root, Path(tmp))
            errors = []
            root.report_callback_exception = lambda _, exc, tb: errors.append(str(exc))
            try:
                # Run the normal discovery and connection callbacks synchronously in the test.
                with patch.object(app,"start",side_effect=lambda label,work,done,**kwargs: done(work())), \
                     patch("desktop.cli_subscriptions") as discover, patch("desktop.Azure") as azure:
                    azure.return_value.inventory.return_value = []
                    discover.return_value = [first, second]
                    app.connect()
                    win = next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
                    press(win,"Azure にログイン")
                    discover.assert_called_once_with(login=True)
                    azure.assert_not_called()
                    choices = next(w for w in widgets(win) if isinstance(w,ttk.Treeview))
                    choices.selection_set("1")
                    root.update()
                    press(win,"この接続先を開く")
                    azure.assert_called_once_with(second.scope,Path(tmp),credential=None,account="user")
                    self.assertEqual(app.scope,second.scope)
                    discover.return_value = [first]
                    app.connect()
                    win = next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
                    press(win,"Azure CLI のログインを使用")
                    discover.assert_called_with(login=False)
                    self.assertEqual(app.scope,first.scope)
                    self.assertFalse(errors,errors)
            finally:
                app.db.close()
                close_test_window(root)

    def test_demo_window_plan_canary_results_and_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.withdraw()
            self.addCleanup(close_test_window, root)
            errors = []
            root.report_callback_exception = lambda typ,exc,tb: errors.append(str(exc))
            app = Console(root,Path(tmp))
            app.connect_demo()
            self.assertEqual(1033,len(app.resources.get_children()))
            app.tag.set("Role=ClientDB")
            self.assertEqual(1031,len(app.resources.get_children()))
            app.resources.selection_set(app.resources.get_children()[:3])
            app.add_targets()
            app.editor()
            editor = next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
            press(editor,"計画を保存して確認")
            self.assertFalse(errors,errors)
            details = next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
            def wait():
                limit = time.monotonic()+15
                while app.busy and time.monotonic() < limit:
                    root.update()
                    time.sleep(.01)
                self.assertFalse(app.busy)
                self.assertFalse(errors,errors)
            with patch("desktop.messagebox.askyesno",return_value=True):
                for expected in (1,3):
                    press(details,"内容を確認して実行")
                    wait()
                    self.assertEqual(expected,app.db.execute("SELECT COUNT(*) FROM tasks WHERE status='done'").fetchone()[0])
            result = next(w for w in widgets(details) if isinstance(w,ttk.Treeview)
                          and "orders" in [w.heading(c,"text") for c in w["columns"]])
            self.assertEqual(3,len(result.get_children()))
            details.destroy()
            app.resources.selection_set(app.resources.get_children()[0])
            app.metrics()
            wait()
            graph = next(w for w in widgets(root) if isinstance(w,tk.Canvas))
            self.assertGreater(len(graph.find_all()),10)
            app.db.close()

    def test_selected_tab_grows_when_switching_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.attributes("-alpha", 0)
            app = Console(root, Path(tmp))
            app.connect_demo()
            tabs = app.tabs
            def tab_size(index):
                def hits(x, y):
                    return str(tabs.tk.call(tabs, "index", f"@{x},{y}")) == str(index)
                xs = [x for x in range(tabs.winfo_width()) if hits(x, pixels(root, 16))]
                midpoint = xs[len(xs) // 2]
                height = sum(hits(midpoint, y) for y in range(pixels(root, 80)))
                return len(xs), height
            try:
                root.update()
                first_selected, second_idle = tab_size(0), tab_size(1)
                tabs.select(1)
                root.update()
                for selected, idle in ((first_selected, tab_size(0)), (tab_size(1), second_idle)):
                    self.assertGreater(selected[0], idle[0])
                    self.assertGreater(selected[1], idle[1])
            finally:
                app.db.close()
                close_test_window(root)


if __name__ == "__main__":
    unittest.main()
