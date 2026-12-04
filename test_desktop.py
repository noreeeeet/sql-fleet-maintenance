"""Exercise the desktop workflow against a separate local demo store."""
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from desktop import Console, create_root, pixels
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
    def test_inventory_sort_and_server_filter_keep_only_visible_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = create_root()
            root.withdraw()
            app = Console(root, Path(tmp))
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
                self.assertEqual([small], app.selected())
                press(root, "表示中を全選択")
                self.assertEqual({small["id"], large["id"]}, set(view.selection()))
                app.search.set("orders")
                app.tag.set("Role=ClientDB")
                app.kind.set("単体 DB")
                self.assertEqual([small], app.selected())
                choose("すべてのサーバー")
                self.assertEqual((other["id"], small["id"]), view.get_children())
                self.assertEqual([small], app.selected())
                choose("east")
                app.search.set("")
                click(0)
                self.assertEqual("リソース名 ▲", view.heading(0, "text"))
                self.assertEqual("容量", view.heading(5, "text"))
                app.install("demo", app.api, records)
                self.assertEqual("east", app.server_filter.get())
                self.assertEqual((large["id"], small["id"]), view.get_children())
                self.assertFalse(view.selection())
                app.install("demo", app.api, [other])
                self.assertEqual("すべてのサーバー", app.server_filter.get())
                self.assertEqual((other["id"],), view.get_children())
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
                with patch.object(app,"start",side_effect=lambda label,work,done: done(work())), \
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
            self.assertEqual(1033,len(app.resources.get_children()))
            app.tag.set("Role=ClientDB")
            self.assertEqual(1031,len(app.resources.get_children()))
            app.resources.selection_set(app.resources.get_children()[:3])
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
                    press(details,"次の範囲を承認")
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
