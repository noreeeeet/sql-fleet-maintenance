"""Windows desktop console for Azure SQL fleet maintenance."""
import json
import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from types import SimpleNamespace

import fleet
from providers import Azure, Demo, METRICS, SqlCancellation, browser_subscriptions, cli_subscriptions, read_cancel

NAVY = "#172d48"
TEAL = "#006e70"
MUTED = "#526576"
BG = "#f3f6f8"
FONT = "Yu Gothic UI"
RESOURCE_COLUMNS = ("リソース名", "種別", "論理サーバー", "所属プール", "SKU", "容量", "状態")
ALL_SERVERS = "すべてのサーバー"
ACTION = {"sql": "SQL・DDL", "index": "インデックス再構築", "scale": "リソース調整"}
STATE = {"pending":"未実行", "running":"結果未確認", "unknown":"結果未確認", "done":"完了",
         "verified-applied":"適用を確認", "verified-not-applied":"未適用を確認", "verified-partial":"部分適用"}
EVENT_NAMES = {**STATE, "planned":"計画を作成", "approved":"実行を承認", "started":"実行開始",
               "cancel-requested":"SQL中断を要求", "cancel-error":"ドライバーの中断応答",
               "stopped":"未開始分を停止", "preflight-blocked":"実行前チェックで停止"}
INDEX_STATS = """SELECT s.name AS schema_name, t.name AS table_name, i.name AS index_name,
       p.page_count, p.avg_fragmentation_in_percent
FROM sys.dm_db_index_physical_stats(DB_ID(), NULL, NULL, NULL, 'LIMITED') AS p
JOIN sys.tables AS t ON t.object_id = p.object_id
JOIN sys.schemas AS s ON s.schema_id = t.schema_id
JOIN sys.indexes AS i ON i.object_id = p.object_id AND i.index_id = p.index_id
WHERE i.type IN (1, 2) AND p.index_level = 0 AND p.page_count >= 1000
ORDER BY p.page_count DESC;"""


def create_root():
    if sys.platform == "win32":
        # The EXE declares this in its manifest. Set it before Tk for source launches too.
        from ctypes import windll
        windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    if sys.platform == "win32":
        root.iconbitmap(default=str(Path(__file__).resolve().parent / "assets" / "sqlfleet.ico"))
    return root


def pixels(widget, logical):
    """Convert a layout distance at 96 DPI to the display's physical pixels."""
    return round(logical * widget.winfo_fpixels("1i") / 96)


def window_size(window, width, height):
    max_width, max_height = window.maxsize()
    window.geometry(f"{min(pixels(window, width), max_width)}x{min(pixels(window, height), max_height)}")


def tree(parent, headings, widths, multi=False):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True)
    cols = list(range(len(headings)))
    view = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended" if multi else "browse")
    for i, (heading, width) in enumerate(zip(headings, widths)):
        view.heading(i, text=heading, anchor="w")
        view.column(i, width=pixels(view, width), minwidth=pixels(view, min(width, 55)), stretch=i == 0)
    sy = ttk.Scrollbar(frame, orient="vertical", command=view.yview)
    sx = ttk.Scrollbar(frame, orient="horizontal", command=view.xview)
    view.configure(yscrollcommand=sy.set, xscrollcommand=sx.set)
    view.grid(row=0, column=0, sticky="nsew")
    sy.grid(row=0, column=1, sticky="ns")
    sx.grid(row=1, column=0, sticky="ew")
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    return view


def clear(view):
    view.delete(*view.get_children())


def button(bar, text, command, primary=False):
    b = ttk.Button(bar, text=text, command=command, style="Accent.TButton" if primary else "TButton")
    b.pack(side="left", padx=(0, 6), pady=3)
    return b


def entry(parent, label, value="", width=18):
    frame = ttk.Frame(parent)
    frame.pack(side="left", padx=(0, 10), fill="x")
    ttk.Label(frame, text=label, foreground=MUTED).pack(anchor="w")
    var = tk.StringVar(value=value)
    ttk.Entry(frame, textvariable=var, width=width).pack(fill="x")
    return var


def text_box(parent, text="", height=6, readonly=False):
    widget = ScrolledText(parent, height=height, wrap="none", font=("Consolas", 10),
                          relief="solid", borderwidth=1, padx=8, pady=6, undo=not readonly)
    widget.insert("1.0", text)
    widget.pack(fill="both", expand=True, pady=(4, 8))
    if readonly:
        widget.configure(state="disabled")
    return widget


def dialog(root, title, geometry):
    win = tk.Toplevel(root)
    win.title(title)
    window_size(win, *map(int, geometry.split("x")))
    win.transient(root)
    win.grab_set()
    body = ttk.Frame(win, padding=16)
    body.pack(fill="both", expand=True)
    return win, body


def local_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%m/%d %H:%M:%S")


def resource_kind(resource):
    if resource["kind"] == "pool":
        return "プール"
    return "プール所属 DB" if resource["pool"] else "単体 DB"


class Console:
    def __init__(self, root, directory):
        self.root = root
        self.directory = directory
        self.db = fleet.store(directory)
        self.scope = "demo"
        self.api = Demo("demo", directory)
        self.catalog = []
        self.by_id = {}
        self.busy = False
        self.active_plan = None
        self.sql_cancel = None
        self.activity_panels = []
        self.activity_text = tk.StringVar()
        self.events = queue.Queue()
        self.status = tk.StringVar(value="準備完了")
        self.context = tk.StringVar()
        self.summary = tk.StringVar()
        self.count = tk.StringVar()
        self.target_count = tk.StringVar()
        self.target_hint = tk.StringVar()
        self.search = tk.StringVar()
        self.kind = tk.StringVar(value="すべて")
        self.sort_column = None
        self.sort_descending = False
        self.tag = tk.StringVar()
        root.title("Azure SQL メンテナンス")
        window_size(root, 1100, 740)
        max_width, max_height = root.maxsize()
        root.minsize(min(pixels(root, 830), max_width), min(pixels(root, 570), max_height))
        root.configure(bg=BG)
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", font=(FONT, 10), background=BG, foreground=NAVY)
        style.configure("TButton", padding=(10, 5))
        style.configure("Accent.TButton", background=TEAL, foreground="white")
        style.map("Accent.TButton", background=[("active", "#00585b")], foreground=[("active","white")])
        style.configure("Treeview", background="white", fieldbackground="white", rowheight=pixels(root, 29))
        style.configure("Treeview.Heading", font=(FONT, 10, "bold"), padding=(5,5))
        style.map("Treeview", background=[("selected", "#cce5e8")], foreground=[("selected", NAVY)])
        tab_padding = (pixels(root, 16), pixels(root, 7))
        selected_padding = (pixels(root, 20), pixels(root, 8))
        style.configure("TNotebook", tabmargins=(pixels(root, 3), pixels(root, 4), pixels(root, 3), 0))
        style.configure("TNotebook.Tab", padding=tab_padding)
        style.map("TNotebook.Tab",
                  padding=[("selected", selected_padding), ("!selected", tab_padding)],
                  expand=[("selected", (0, pixels(root, 3), 0, 0))],
                  background=[("selected", TEAL), ("active", "#d7e6e9"), ("!selected", "#e6ecef")],
                  foreground=[("selected", "white"), ("!selected", NAVY)],
                  font=[("selected", (FONT, 10, "bold")), ("!selected", (FONT, 10))])
        head = tk.Frame(root, bg=NAVY, padx=20, pady=11)
        head.pack(fill="x")
        tk.Label(head, text="Azure SQL メンテナンス", font=(FONT, 18, "bold"),
                 bg=NAVY, fg="white").pack(side="left")
        ttk.Button(head, text="接続先を変更", command=self.connect).pack(side="right")
        tk.Label(head, textvariable=self.context, bg=NAVY, fg="#cae5e9",
                 padx=12, font=(FONT, 10)).pack(side="right")
        foot = ttk.Frame(root, padding=(16, 6))
        foot.pack(side="bottom", fill="x")
        self.spinner = ttk.Progressbar(foot, mode="indeterminate", length=70)
        self.spinner.pack(side="right")
        ttk.Label(foot, textvariable=self.status).pack(side="left")
        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=16, pady=(14, 0))
        inv = ttk.Frame(self.tabs, padding=12)
        hist = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(inv, text="リソース台帳")
        self.tabs.add(hist, text="計画と実行結果")
        ttk.Label(inv, textvariable=self.summary, font=(FONT, 14, "bold")).pack(anchor="w", pady=(0, 8))
        filters = ttk.Frame(inv)
        filters.pack(fill="x", pady=(0, 8))
        servers = ttk.Frame(filters)
        servers.pack(side="top", fill="x", pady=(0, 5))
        ttk.Label(servers, text="論理サーバー").pack(side="left")
        self.server_filter = ttk.Combobox(servers, state="readonly", width=32)
        self.server_filter.pack(side="left", padx=(4, 12))
        self.server_filter.bind("<<ComboboxSelected>>", lambda _: self.filter())
        ttk.Button(servers, text="再取得", command=self.refresh).pack(side="right")
        ttk.Label(filters, text="検索").pack(side="left")
        ttk.Entry(filters, textvariable=self.search, width=24).pack(side="left", padx=(4,12))
        ttk.Combobox(filters, state="readonly", width=12, textvariable=self.kind,
                     values=("すべて","プール所属 DB","単体 DB","プール")).pack(side="left")
        ttk.Label(filters, text="タグ (キー=値)").pack(side="left", padx=(12,4))
        ttk.Entry(filters, textvariable=self.tag, width=18).pack(side="left")
        for var in (self.search, self.tag, self.kind):
            var.trace_add("write", lambda *_: self.filter())
        ttk.Label(inv, textvariable=self.target_hint, foreground=MUTED, wraplength=pixels(root, 720)).pack(
            side="bottom", anchor="w", pady=(5, 0))
        lists = ttk.Frame(inv)
        lists.pack(fill="both", expand=True)
        lists.columnconfigure(0, weight=3, uniform="lists")
        lists.columnconfigure(1, weight=2, uniform="lists")
        lists.rowconfigure(0, weight=1)
        left, right = ttk.Frame(lists), ttk.Frame(lists)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        right.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        ttk.Label(left, textvariable=self.count, font=(FONT, 11, "bold")).pack(anchor="w")
        ttk.Label(right, textvariable=self.target_count, font=(FONT, 11, "bold")).pack(anchor="w")
        left_bar, right_bar = ttk.Frame(left), ttk.Frame(right)
        for bar in (left_bar, right_bar):
            bar.pack(side="bottom", fill="x", pady=(4, 0))
        button(left_bar, "表示中を全選択", lambda: self.resources.selection_set(self.resources.get_children()))
        self.add_button = button(left_bar, "対象に追加 →", self.add_targets, True)
        button(left_bar, "負荷グラフ", self.metrics)
        self.remove_button = button(right_bar, "← 対象から外す", self.remove_targets)
        self.plan_button = button(right_bar, "計画を作成", self.editor, True)
        self.resources = tree(left, RESOURCE_COLUMNS, [185,105,120,125,110,95,80], True)
        self.resources.column(0, minwidth=pixels(root, 140))
        self.targets = tree(right, ["リソース名", "論理サーバー", "種別", "所属プール"], [165,105,100,115], True)
        self.targets.column(0, minwidth=pixels(root, 120))
        self.targets.bind("<<TreeviewSelect>>", lambda _: self.remove_button.state(
            ["!disabled"] if self.targets.selection() else ["disabled"]))
        self.remove_button.state(["disabled"])
        self.targets.bind("<Double-1>", lambda e: self.metrics(self.targets)
                          if self.targets.identify_region(e.x, e.y) == "cell" and self.targets.identify_row(e.y) else None)
        for column in range(len(RESOURCE_COLUMNS)):
            self.resources.heading(column, command=lambda c=column: self.sort_resources(c))
        self.resources.bind("<<TreeviewSelect>>", lambda _: self.selection_count())
        self.resources.bind("<Double-1>", lambda e: self.metrics()
                            if self.resources.identify_region(e.x, e.y) == "cell" and self.resources.identify_row(e.y) else None)
        bar = ttk.Frame(hist)
        bar.pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Label(hist, text="計画を選んで、実行の承認・対象ごとの結果・中断後の確認を行えます。").pack(anchor="w", pady=(0, 8))
        button(bar, "選んだ計画を開く", self.open_selected, True)
        button(bar, "履歴を更新", self.history)
        self.jobs = tree(hist, ["操作","先行対象（サーバー / 名前）","総数","完了","状態","作成日時","有効期限","計画 ID"],
                         [150,230,60,60,155,115,115,165])
        self.jobs.bind("<Double-1>", lambda _: self.open_selected())
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.install(self.scope, self.api, self.api.inventory())
        root.after(100, self.dispatch)

    def close(self):
        if self.busy:
            messagebox.showinfo("処理中", "処理の完了後に終了してください。実行中の計画は後続停止できます。")
            return
        self.db.close()
        self.root.destroy()

    def stop_plan(self, plan, parent, interrupt=False):
        handle = self.sql_cancel if interrupt and self.active_plan == plan else None
        title = "実行中のSQLも中断" if handle else "未開始分を停止"
        message = ("未開始分を停止し、この計画で実行中の全SQLに中断を要求しますか？\n"
                   "完了済みの変更は維持されます。結果未確認の対象は終了後に確認してください。" if handle else
                   "この計画の未開始分を停止しますか？\n開始済みの処理は完了まで追跡します。")
        if not messagebox.askyesno(title, message + "\n残作業は新しい計画で実行してください。", parent=parent, default="no"):
            return
        with self.db:
            changed = self.db.execute("""UPDATE plans SET stop=1 WHERE id=? AND stop=0 AND EXISTS
                (SELECT 1 FROM tasks WHERE plan=? AND status IN ('pending','running'))""", (plan, plan))
            if changed.rowcount:
                fleet.audit(self.db, plan, None, "stopped")
            if handle and handle is self.sql_cancel and not handle.requested.is_set():
                fleet.audit(self.db, plan, None, "cancel-requested")
                handle.requested.set()
                def interrupt_sql():
                    for error in handle.interrupt():
                        self.events.put(("cancel-error", plan, error))
                threading.Thread(target=interrupt_sql, daemon=True).start()
        if self.active_plan == plan:
            self.update_activity()

    def update_activity(self):
        elapsed = int(time.monotonic() - self.started_at)
        self.next_tick = time.monotonic() + 1
        detail = ""
        stopping = False
        can_stop = True
        if self.active_plan:
            plan = self.active_plan
            counts = dict(self.db.execute("SELECT status, COUNT(*) FROM tasks WHERE plan=? GROUP BY status", (plan,)))
            stopping = bool(self.db.execute("SELECT stop FROM plans WHERE id=?", (plan,)).fetchone()[0])
            can_stop = bool(counts.get("pending"))
            detail = (f"完了 {counts.get('done', 0):,} / 全 {sum(counts.values()):,} 件"
                      f"　実行中 {counts.get('running', 0):,} 件　未開始 {counts.get('pending', 0):,} 件")
            if counts.get("unknown"):
                detail += f"　結果未確認 {counts['unknown']} 件"
            if self.sql_cancel and self.sql_cancel.requested.is_set():
                detail += "　SQL中断要求済み・結果を確認中"
            elif stopping:
                detail += "　停止受付済み・開始済みの処理を確認中"
            elif not can_stop and counts.get("running"):
                detail += "　開始済みの処理の完了待ち"
        elif self.cancel_read is not None and self.cancel_read.is_set():
            stopping = True
            detail = "中止受付済み・通信の終了を待っています"
        self.activity_text.set(f"{self.operation}　経過 {elapsed // 60}:{elapsed % 60:02d}" + ("\n" + detail if detail else ""))
        for panel, cancel, interrupt in self.activity_panels:
            if cancel and panel.winfo_exists():
                cancel.state(["disabled"] if stopping or not can_stop else ["!disabled"])
            if interrupt and panel.winfo_exists():
                interrupt.state(["disabled"] if self.sql_cancel.requested.is_set() else ["!disabled"])

    def activity_panel(self, parent, before):
        panel = ttk.Frame(parent, padding=(12, 5))
        panel.pack(before=before, fill="x")
        cancel = interrupt = None
        if self.sql_cancel:
            interrupt = ttk.Button(panel, text="実行中のSQLも中断", command=lambda: self.stop_plan(self.active_plan, parent, True))
            interrupt.pack(side="right")
        if self.active_plan:
            cancel = ttk.Button(panel, text="未開始分を停止", command=lambda: self.stop_plan(self.active_plan, parent))
        elif self.cancel_read is not None:
            def cancel_fetch():
                self.cancel_read.set()
                self.update_activity()
            cancel = ttk.Button(panel, text="取得を中止", command=cancel_fetch)
        if cancel:
            cancel.pack(side="right")
        ttk.Label(panel, textvariable=self.activity_text, foreground=TEAL,
                  font=(FONT, 10, "bold"), wraplength=pixels(parent, 450)).pack(side="left")
        self.activity_panels.append((panel, cancel, interrupt))

    def start(self, label, work, done, failed=None, *, cancellable_read=False):
        if self.busy:
            raise ValueError("処理の完了をお待ちください")
        self.busy = True
        self.operation = label
        self.started_at = time.monotonic()
        self.cancel_read = threading.Event() if cancellable_read else None
        cancel_event = self.cancel_read
        self.status.set(label)
        self.spinner.start()
        containers = [(self.root, self.tabs)]
        owner = self.root.grab_current()
        if owner and owner.winfo_toplevel() != self.root:
            window = owner.winfo_toplevel()
            containers.append((window, window.winfo_children()[0]))
        for parent, before in containers:
            self.activity_panel(parent, before)
        self.update_activity()
        def worker():
            context = read_cancel.set(cancel_event)
            try:
                self.events.put(("done", done, work()))
            except fleet.PlanStopped:
                self.events.put(("stopped", failed, None))
            except Exception as exc:
                self.events.put(("error", failed, str(exc)))
            finally:
                read_cancel.reset(context)
        threading.Thread(target=worker, daemon=True).start()

    def dispatch(self):
        try:
            while True:
                kind, callback, data = self.events.get_nowait()
                if kind == "cancel-error":
                    with self.db:
                        fleet.audit(self.db, callback, None, "cancel-error", data)
                    continue
                if kind == "progress":
                    self.status.set(data)
                    continue
                stopped = self.active_plan and self.db.execute("SELECT stop FROM plans WHERE id=?", (self.active_plan,)).fetchone()[0]
                cancelled = self.cancel_read is not None and self.cancel_read.is_set()
                sql_interrupted = self.sql_cancel and self.sql_cancel.requested.is_set()
                self.busy = False
                for panel, _, _ in self.activity_panels:
                    if panel.winfo_exists():
                        panel.destroy()
                self.activity_panels.clear()
                self.spinner.stop()
                self.active_plan = None
                self.sql_cancel = None
                if cancelled:
                    self.status.set("取得を中止しました")
                elif kind == "stopped":
                    self.status.set("未開始分を停止しました")
                    if callback:
                        callback()
                elif kind == "error":
                    self.status.set("SQL中断後の結果を確認してください" if sql_interrupted else "処理を停止しました")
                    if callback:
                        callback()
                    if sql_interrupted:
                        messagebox.showinfo("SQL中断後の結果", "「対象ごとの状態」で結果未確認の行を確認してください。\n\n" + data,
                                            parent=self.root.grab_current() or self.root)
                    else:
                        messagebox.showerror("処理を停止しました", data, parent=self.root.grab_current() or self.root)
                else:
                    self.status.set("停止受付後の処理が終了しました" if stopped else "完了")
                    callback(data)
        except queue.Empty:
            pass
        finally:
            if self.busy and time.monotonic() >= self.next_tick:
                self.update_activity()
            self.root.after(100, self.dispatch)

    def install(self, scope, api, catalog):
        current = {r["id"]: r for r in catalog}
        retained = []
        if scope == self.scope and api is self.api:
            for rid in self.targets.get_children():
                if rid in current and self.by_id[rid]["uid"] == current[rid]["uid"]:
                    retained.append(rid)
        clear(self.targets)
        server = self.server_filter.get() if scope == self.scope else ALL_SERVERS
        servers = sorted({r["server"] for r in catalog}, key=str.casefold)
        self.server_filter.configure(values=(ALL_SERVERS, *servers))
        self.server_filter.set(server if server in servers else ALL_SERVERS)
        self.scope, self.api, self.catalog = scope, api, catalog
        self.by_id = current
        self.insert_targets(retained)
        self.context.set("デモ環境  /  ローカル" if scope == "demo" else
                         f"Azure  /  {getattr(api,'account','') or 'CLI'}  /  {api.sub[:8]}")
        dbs = [r for r in catalog if r["kind"] == "db"]
        pooled = sum(bool(r["pool"]) for r in dbs)
        self.summary.set(f"{len(dbs):,} データベース     {pooled:,} プール所属     {len(dbs)-pooled:,} 単体     "
                         f"{len(catalog)-len(dbs):,} プール")
        self.filter(preserve_selection=False)
        self.update_targets()
        self.history()

    def refresh(self):
        self.start("台帳を取得しています", self.api.inventory, lambda catalog: self.install(self.scope,self.api,catalog), cancellable_read=True)

    def connect(self):
        if self.busy:
            raise ValueError("処理中は接続先を変更できません")
        win, body = dialog(self.root, "接続先", "800x460")
        self.db.execute("CREATE TABLE IF NOT EXISTS connection(tenant TEXT,subscription TEXT,client TEXT)")
        saved = self.db.execute("SELECT tenant,client FROM connection LIMIT 1").fetchone() or ("","")
        client = tk.StringVar(value=saved[1] or "")
        hint = tk.StringVar(value=(saved[0] or "") if saved[1] else "")

        def connect_to(choice, credential, client_id):
            scope = choice.scope
            def fetch():
                api = Azure(scope, self.directory, credential=credential, account=choice.account)
                return scope, api, api.inventory()
            def connected(result):
                if not win.winfo_exists():
                    return
                with self.db:
                    self.db.execute("DELETE FROM connection")
                    self.db.execute("INSERT INTO connection VALUES (?,?,?)",(choice.tenant,choice.id,client_id))
                win.destroy()
                self.install(*result)
            self.start(f"{choice.name} の台帳を取得しています", fetch, connected, cancellable_read=True)

        def choose(choices, credential, client_id):
            if not win.winfo_exists():
                return
            if len(choices) == 1:
                connect_to(choices[0], credential, client_id)
                return
            for child in body.winfo_children():
                child.destroy()
            ttk.Label(body,text="接続するサブスクリプションを選択",font=(FONT,14,"bold")).pack(anchor="w",pady=8)
            actions = ttk.Frame(body)
            actions.pack(side="bottom",fill="x")
            view = tree(body,["サブスクリプション名","アカウント","サブスクリプション ID","テナント ID"],
                        [210,170,280,280])
            for i, choice in enumerate(choices):
                view.insert("","end",iid=str(i),values=(choice.name,choice.account,choice.id,choice.tenant))
            def select():
                if view.selection() and not self.busy:
                    connect_to(choices[int(view.selection()[0])],credential,client_id)
            accept = button(actions,"この接続先を開く",select,True)
            accept.state(["disabled"])
            view.bind("<<TreeviewSelect>>",lambda _: accept.state(["!disabled"] if view.selection() else ["disabled"]))
            view.bind("<Double-1>",lambda _: select())
            button(actions,"キャンセル",win.destroy)

        def discover(method):
            if self.busy:
                return
            client_id = client.get().strip() if method == "browser" else ""
            tenant_hint = hint.get().strip()
            def fetch():
                if method == "browser":
                    return browser_subscriptions(client_id, tenant_hint)
                return cli_subscriptions(login=method == "login"), None
            self.start("サインインと接続先の取得を待っています", fetch,
                       lambda result: choose(*result, client_id))

        def demo():
            if self.busy:
                return
            win.destroy()
            api = Demo("demo", self.directory)
            self.install("demo", api, api.inventory())

        ttk.Label(body,text="Azure に接続",font=(FONT,15,"bold")).pack(anchor="w",pady=(0,6))
        ttk.Label(body,text="Azure CLI でサインインすると、アクセスできる接続先を自動取得します。").pack(anchor="w")
        actions = ttk.Frame(body)
        actions.pack(fill="x",pady=8)
        button(actions,"Azure にログイン",lambda: discover("login"),True)
        button(actions,"Azure CLI のログインを使用",lambda: discover("cached"))
        button(actions,"デモ環境",demo)
        ttk.Separator(body).pack(fill="x",pady=10)
        ttk.Label(body,text="組織の登録済みアプリで接続",font=(FONT,11,"bold")).pack(anchor="w")
        for label, var in (("アプリのクライアント ID",client),("テナント ID（シングルテナントアプリ・ゲスト接続で必要な場合）",hint)):
            ttk.Label(body,text=label).pack(anchor="w",pady=(6,0))
            ttk.Entry(body,textvariable=var).pack(fill="x")
        browser_bar = ttk.Frame(body)
        browser_bar.pack(fill="x",pady=6)
        button(browser_bar,"登録済みアプリでサインイン",lambda: discover("browser"))

    def sort_resources(self, column):
        self.sort_descending = column == self.sort_column and not self.sort_descending
        self.sort_column = column
        for i, title in enumerate(RESOURCE_COLUMNS):
            arrow = (" ▼" if self.sort_descending else " ▲") if i == column else ""
            self.resources.heading(i, text=title + arrow)
        self.filter()

    def filter(self, preserve_selection=True):
        selected = set(self.resources.selection()) if preserve_selection else set()
        clear(self.resources)
        search = self.search.get().strip().casefold()
        tag = self.tag.get().strip()
        server = self.server_filter.get()
        kind_filter = self.kind.get()
        chosen = set(self.targets.get_children())
        rows = []
        for r in self.catalog:
            if r["id"] in chosen:
                continue
            if server != ALL_SERVERS and r["server"] != server:
                continue
            kind = resource_kind(r)
            if kind_filter not in ("すべて",kind):
                continue
            if search and search not in (r["id"] + " " + r["pool"]).casefold():
                continue
            if tag and tag not in [f"{k}={v}" for k,v in r["tags"].items()]:
                continue
            capacity = "プール共有" if r["pool"] else r["sku"].get("capacity")
            values = (r["name"], kind, r["server"], r["pool"].rsplit("/", 1)[-1] or "—",
                      r["sku"].get("name") or "", capacity if capacity is not None else "—", r["state"] or "")
            rows.append((r["id"], values))
        column = self.sort_column
        if column == RESOURCE_COLUMNS.index("容量"):
            rows.sort(key=lambda row: -1 if isinstance(row[1][column], str) else row[1][column],
                      reverse=self.sort_descending)
        elif column is not None:
            rows.sort(key=lambda row: row[1][column].casefold(), reverse=self.sort_descending)
        for rid, values in rows:
            self.resources.insert("", "end", iid=rid, values=values)
        if selected:
            self.resources.selection_set([rid for rid, _ in rows if rid in selected])
        self.selection_count()

    def selection_count(self):
        count = len(self.resources.selection())
        self.count.set(f"候補 {len(self.resources.get_children()):,} 件   /   選択 {count:,} 件")
        self.add_button.state(["!disabled"] if count else ["disabled"])

    def insert_targets(self, ids):
        for rid in ids:
            r = self.by_id[rid]
            self.targets.insert("", "end", iid=rid, values=(r["name"], r["server"], resource_kind(r),
                                                           r["pool"].rsplit("/", 1)[-1] or "—"))

    def add_targets(self):
        self.insert_targets(self.resources.selection())
        self.filter()
        self.update_targets()

    def remove_targets(self):
        self.targets.delete(*self.targets.selection())
        self.filter()
        self.update_targets()

    def update_targets(self):
        ids = self.targets.get_children()
        pools = sum(self.by_id[rid]["kind"] == "pool" for rid in ids)
        self.target_count.set(f"選択済み   DB {len(ids)-pools:,} 件   /   プール {pools:,} 件")
        allowed = bool(ids) and (not pools or len(ids) == 1)
        self.plan_button.state(["!disabled"] if allowed else ["disabled"])
        if not ids:
            hint = "左の候補を選んで「対象に追加」を押してください。"
        elif pools and len(ids) > 1:
            hint = "プールの調整は対象をプール1件にしてください。SQL・インデックス再構築はDBだけを対象にできます。"
        elif len(ids) == 1 and pools:
            hint = "このプールの共有容量を調整できます。変更は所属する全DBに影響します。"
        elif len(ids) == 1 and not self.by_id[ids[0]]["pool"]:
            hint = "この単体DBで SQL・インデックス再構築・リソース調整を計画できます。"
        else:
            hint = "選択済みDBで SQL・インデックス再構築を計画できます。容量の調整は単体DBまたはプール1件を選んでください。"
        self.target_hint.set(hint)

    def metrics(self, view=None):
        selected = [self.by_id[rid] for rid in (view or self.resources).selection()]
        if len(selected) != 1:
            raise ValueError("グラフを表示するリソースを 1 件選択してください")
        resource = selected[0]
        win, body = dialog(self.root, "リソース負荷", "850x510")
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        ids = [resource["id"]] + ([resource["pool"]] if resource["pool"] else [])
        choice, period = tk.StringVar(value=ids[0]), tk.StringVar(value="60")
        ttk.Combobox(toolbar, values=ids, textvariable=choice, state="readonly", width=48).pack(side="left")
        ttk.Combobox(toolbar, values=("15","60","1440"), textvariable=period, state="readonly", width=6).pack(side="left")
        ttk.Label(toolbar,text="分").pack(side="left")
        caption = tk.StringVar()
        ttk.Label(body,textvariable=caption,font=(FONT,12,"bold")).pack(anchor="w",pady=8)
        canvas = tk.Canvas(body,background="white",highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        cache = []
        def draw(_=None):
            canvas.delete("all")
            if not cache:
                return
            w,h = canvas.winfo_width(),canvas.winfo_height()
            times = sorted({r["time"] for r in cache})
            left, right = pixels(canvas, 50), w - pixels(canvas, 24)
            top, bottom = pixels(canvas, 40), h - pixels(canvas, 42)
            coords = {t: left + (right-left)*i/max(1,len(times)-1) for i,t in enumerate(times)}
            for pct in (0,25,50,75,100):
                y = bottom - (bottom-top)*pct/100
                canvas.create_line(left,y,right,y,fill="#dce4e8")
                canvas.create_text(left-pixels(canvas, 7),y,text=f"{pct}%",anchor="e",fill=MUTED)
            for idx,(metric,color,label) in enumerate(zip(METRICS,(TEAL,"#be7019","#6357aa"),("CPU","データ I/O","ログ I/O"))):
                matches = sorted((r for r in cache if r["metric"] == metric),key=lambda r:r["time"])
                xy = [(coords[r["time"]],bottom-(bottom-top)*r["maximum"]/100) for r in matches]
                if len(xy)>1:
                    canvas.create_line(*[v for point in xy for v in point],fill=color,width=2)
                if xy:
                    x,y = xy[-1]
                    canvas.create_oval(x-3,y-3,x+3,y+3,fill=color,outline=color)
                peak = f"{max(r['maximum'] for r in matches):.1f}%" if matches else "欠測"
                canvas.create_text(left+idx*(right-left)/3,pixels(canvas,17),text=f"{label}  最大 {peak}",fill=color,anchor="w")
            canvas.create_text(left,h-pixels(canvas,20),text=local_time(times[0]),anchor="w",fill=MUTED)
            canvas.create_text(right,h-pixels(canvas,20),text=local_time(times[-1]),anchor="e",fill=MUTED)
        def fetch():
            rid, minutes = choice.get(), int(period.get())
            def loaded(data):
                if win.winfo_exists():
                    cache[:] = data
                    caption.set(f"{rid.rsplit('/',1)[-1]}   /   過去 {minutes} 分   /   " +
                                ("区間最大値" if data else "測定値なし"))
                    draw()
            self.start("負荷データを取得しています",lambda: self.api.metrics(rid,minutes),loaded, cancellable_read=True)
        button(toolbar,"表示",fetch,True)
        canvas.bind("<Configure>",draw)
        fetch()

    def editor(self):
        ids = list(self.targets.get_children())
        if not ids or self.plan_button.instate(["disabled"]):
            raise ValueError(self.target_hint.get())
        first = self.by_id[ids[0]]
        can_scale = len(ids) == 1 and not first["pool"]
        if self.busy:
            raise ValueError("処理の完了をお待ちください")
        win, body = dialog(self.root, "メンテナンス計画を作成", "900x720")
        ttk.Label(body, text=f"メンテナンス計画   /   {len(ids):,} 件", font=(FONT,16,"bold")).pack(anchor="w")
        ttk.Label(body, text=self.target_hint.get(), foreground=MUTED).pack(anchor="w")
        ttk.Label(body, text="先行実行するリソース").pack(anchor="w",pady=(8,0))
        canary = tk.StringVar(value=ids[0])
        ttk.Combobox(body,textvariable=canary,values=ids,state="readonly").pack(fill="x",pady=(0,6))
        bottom = ttk.Frame(body)
        bottom.pack(side="bottom",fill="x")
        options = ttk.Frame(body)
        options.pack(side="bottom",fill="x",pady=8)
        batch = entry(options,"バッチ件数","20",12)
        parallel = entry(options,"最大同時 DB 数",str(fleet.DEFAULT_PARALLEL),12)
        ceiling = entry(options,"負荷上限 (%)","80",12)
        timeout = entry(options,"SQL タイムアウト (秒)","120",17)
        hours = entry(options,"計画の有効時間","8",12)
        actions = ttk.Notebook(body)
        actions.pack(fill="both",expand=True,pady=5)
        pages = {}
        for key, label in ACTION.items():
            pages[key] = ttk.Frame(actions,padding=10)
            actions.add(pages[key],text=label)
        demo = self.scope == "demo"
        default_sql = "SELECT COUNT(*) AS orders, SUM(amount) AS total FROM orders;" if demo else "SELECT DB_NAME() AS database_name, SYSUTCDATETIME() AS observed_utc;"
        sqlbar = ttk.Frame(pages["sql"])
        sqlbar.pack(fill="x")
        def replace(text):
            sql.delete("1.0","end")
            sql.insert("1.0", text)
        def import_sql():
            name = filedialog.askopenfilename(parent=win,filetypes=[("SQL","*.sql"),("すべて","*.*")])
            if name:
                replace(fleet.script(Path(name)))
        button(sqlbar,"SQL ファイルを開く",import_sql)
        button(sqlbar,"インデックス診断 SQL",lambda: replace(
            "SELECT name, tbl_name FROM sqlite_master WHERE type='index';" if demo else INDEX_STATS))
        sql = text_box(pages["sql"], default_sql, height=6)
        idx = ttk.Frame(pages["index"])
        idx.pack(fill="x",pady=5)
        schema = entry(idx,"スキーマ","dbo")
        table = entry(idx,"テーブル","orders" if demo else "")
        index = entry(idx,"インデックス","ix_orders_amount" if demo else "")
        ttk.Label(pages["index"],text="指定したインデックスをオンラインで再構築します。ロック競合時は自身の処理を中止します。",wraplength=690).pack(anchor="w",pady=12)
        if can_scale:
            sku_info = first["sku"]
            impact = "この単体DBに適用します。"
            if first["kind"] == "pool":
                members = sum(r["pool"].casefold() == first["id"].casefold() for r in self.catalog)
                impact = f"このプールの共有容量を変更します。影響する所属DBは {members:,} 件です。"
            ttk.Label(pages["scale"], text=f"{resource_kind(first)}   {first['server']} / {first['name']}").pack(anchor="w")
            ttk.Label(pages["scale"], text=f"現在の SKU   {sku_info.get('name', '—')}    容量   {sku_info.get('capacity', '—')}").pack(anchor="w")
            scale = ttk.Frame(pages["scale"])
            scale.pack(fill="x",pady=5)
            sku = entry(scale,"変更後の SKU 名",sku_info.get("name",""))
            capacity = entry(scale,"変更後の容量",str(sku_info.get("capacity","")))
            ttk.Label(pages["scale"], text=impact + " 料金の変動や接続の瞬断が生じる場合があります。",
                      wraplength=690).pack(anchor="w",pady=12)
        else:
            actions.tab(pages["scale"], state="disabled")
        ttk.Label(body,text="SQL・再構築の事前条件（任意）　成立時に数値 1 を返す SELECT").pack(anchor="w")
        check = text_box(body,height=2)
        def save():
            action = list(ACTION)[actions.index("current")]
            args = fleet.parser().parse_args(["plan",action])
            args.id, args.canary = ids, canary.get()
            args.batch = fleet.bounded(1,fleet.MAX_BATCH)(batch.get())
            if action != "scale":
                args.parallel = fleet.bounded(1,fleet.MAX_PARALLEL)(parallel.get())
            args.ceiling = fleet.bounded(1,100)(ceiling.get())
            args.timeout = fleet.bounded(1,3600)(timeout.get())
            args.hours = fleet.bounded(1,48)(hours.get())
            args.sql_text = sql.get("1.0","end-1c").strip()
            args.check_text = check.get("1.0","end-1c").strip()
            args.schema,args.table,args.index = [v.get().strip() for v in (schema,table,index)]
            if action == "scale":
                args.sku = sku.get().strip()
                args.capacity = fleet.bounded(1,100000)(capacity.get())
            plan = fleet.create(self.db,self.api,self.scope,args,self.catalog)
            win.destroy()
            self.tabs.select(1)
            self.history()
            self.jobs.selection_set(plan)
            self.details(plan)
        button(bottom,"計画を保存して確認",save,True)
        button(bottom,"閉じる",win.destroy)
        if first["kind"] == "pool":
            actions.select(pages["scale"])
            for key in ("sql", "index"):
                actions.tab(pages[key], state="disabled")

    def history(self):
        previous = self.jobs.selection()
        clear(self.jobs)
        query = """SELECT p.*, COUNT(*) AS total, SUM(t.status='done') AS done,
                   SUM(t.status IN ('unknown','running')) AS uncertain,
                   SUM(t.status LIKE 'verified-%') AS verified, MAX(CASE WHEN t.n=1 THEN t.target END) AS first_target
                   FROM plans p JOIN tasks t ON t.plan=p.id WHERE p.scope=? GROUP BY p.id ORDER BY p.created DESC"""
        for r in self.db.execute(query,(self.scope,)):
            status = ("停止受付済み" if self.active_plan == r["id"] and r["stop"] else
                      "実行中" if self.active_plan == r["id"] else "結果の確認が必要" if r["uncertain"] else
                      "確認記録済み・終了" if r["verified"] else "完了" if r["done"] == r["total"] else "停止済み" if r["stop"] else
                      "期限切れ" if r["expires"] <= fleet.now().isoformat() else "承認待ち")
            target = json.loads(r["first_target"])
            self.jobs.insert("","end",iid=r["id"],values=(ACTION[json.loads(r["spec"])["action"]],
                f"{target['server']} / {target['name']}",r["total"],r["done"],status,
                local_time(r["created"]),local_time(r["expires"]),r["id"]))
        if previous and self.jobs.exists(previous[0]):
            self.jobs.selection_set(previous[0])

    def open_selected(self):
        ids = self.jobs.selection()
        if ids:
            self.details(ids[0])

    def details(self, plan):
        win, body = dialog(self.root, f"計画 {plan}", "1000x680")
        if self.busy and self.active_plan == plan:
            self.activity_panel(win, body)
            self.update_activity()
        p,spec,rows = fleet.load(self.db,plan,self.scope)
        title = tk.StringVar()
        ttk.Label(body,textvariable=title,font=(FONT,15,"bold")).pack(anchor="w")
        ttk.Label(body,text=f"接続先   {self.scope}     計画   {plan}     期限   {local_time(p['expires'])}").pack(anchor="w",pady=(1,6))
        bar = ttk.Frame(body)
        bar.pack(side="bottom",fill="x",pady=(5,0))
        footer = tk.StringVar()
        ttk.Label(body,textvariable=footer).pack(side="bottom",anchor="w",pady=4)
        notebook = ttk.Notebook(body)
        notebook.pack(fill="both",expand=True)
        tabs = {}
        for label in ("操作内容","対象ごとの状態","実行結果","操作の記録"):
            tabs[label] = ttk.Frame(notebook,padding=7)
            notebook.add(tabs[label],text=label)
        first = json.loads(rows[0]["target"])
        description = [f"先行対象   {first['id']}", f"対象数   {len(rows)} 件   /   先行後は {spec['batch']} 件ずつ承認"]
        if spec["action"] == "scale":
            description = [f"変更対象   {resource_kind(first)}   {first['id']}",
                           "現在の SKU   "+fleet.encode(first["sku"]),"変更後の SKU   "+fleet.encode(spec["sku"])]
            if "members" in spec:
                description += [f"影響する所属 DB   {len(spec['members'])} 件"] + [m[0] for m in spec["members"]]
        else:
            description += [f"最大同時 DB 数   {spec.get('parallel', 1)} 件   /   同じプールは常に 1 件ずつ",
                            f"負荷上限   {spec['ceiling']}%    SQL タイムアウト   {spec['timeout']} 秒",
                            "事前条件",spec.get("check") or "指定なし","実行 SQL",spec["sql"]]
        text_box(tabs["操作内容"],"\n\n".join(description),readonly=True)
        target_tab = tabs["対象ごとの状態"]
        verify_bar = ttk.Frame(target_tab)
        guidance = tk.StringVar()
        ttk.Label(verify_bar, textvariable=guidance, wraplength=pixels(win, 600)).pack(side="left")
        targets = tree(target_tab,["順番","状態","リソース ID","エラー"],[60,135,560,360])
        result_frame = tabs["実行結果"]
        result_bar = ttk.Frame(result_frame)
        result_bar.pack(fill="x")
        output_page = tk.IntVar(value=1)
        pager = tk.StringVar()
        def page(step):
            output_page.set(max(1,output_page.get()+step))
            render_results()
        button(result_bar,"前へ",lambda:page(-1))
        next_button = button(result_bar,"次へ",lambda:page(1))
        ttk.Label(result_bar,textvariable=pager).pack(side="left",padx=8)
        out = tree(result_frame,["DB / リソース","結果セット","行","結果"],[190,85,55,280])
        out.bind("<Double-1>", lambda _: self.inspect_result(out))
        events = tree(tabs["操作の記録"],["日時","端末ユーザー","順番","操作","詳細"],[145,135,60,140,470])
        def render_results():
            clear(out)
            start = (output_page.get()-1)*200
            seen = 0
            records = []
            headers = {}
            query = "SELECT target,result,error FROM tasks WHERE plan=? AND (result IS NOT NULL OR error IS NOT NULL) ORDER BY n"
            for r in self.db.execute(query,(plan,)):
                name = json.loads(r["target"])["id"]
                for i,s in enumerate(json.loads(r["result"] or "[]") or [{}],1):
                    vals = s.get("rows") or [None]
                    for j,val in enumerate(vals,1):
                        if seen >= start+200:
                            break
                        if seen >= start:
                            label = name.rsplit("/",1)[-1]
                            cells = {}
                            occurrences = Counter()
                            for k,v in zip(s.get("columns",[]), val or []):
                                occurrences[k] += 1
                                key = (k,occurrences[k])
                                headers[key] = k if occurrences[k] == 1 else f"{k} ({occurrences[k]})"
                                cells[key] = "NULL" if v is None else str(v)
                            detail = "" if val is not None else (r["error"] or fleet.encode(s))
                            if s.get("truncated"):
                                detail += "   [結果に保存上限あり]"
                            records.append((label,i,j,cells,detail,name))
                        seen += 1
                    else:
                        continue
                    break
                else:
                    continue
                next_button.state(["!disabled"])
                break
            else:
                next_button.state(["disabled"])
            headings = ["DB / リソース","結果セット","行",*headers.values(),"詳細"]
            out.configure(columns=list(range(len(headings))))
            for idx,heading in enumerate(headings):
                out.heading(idx,text=heading,anchor="w")
                width = 170 if idx == 0 else 78 if idx in (1,2) else 140
                out.column(idx,width=pixels(out, width),minwidth=pixels(out, 45),stretch=idx == len(headings)-1)
            for label,i,j,cells,detail,name in records:
                out.insert("","end",values=(label,i,j,*[cells.get(k,"") for k in headers],detail),tags=(name,))
            pager.set(f"{output_page.get()} ページ   /   表示 {len(out.get_children())} 行")
        def refresh():
            if not win.winfo_exists():
                self.history()
                return
            p,spec,rows = fleet.load(self.db,plan,self.scope)
            counts = Counter(r["status"] for r in rows)
            title.set(f"{ACTION[spec['action']]}   /   {counts['done']:,} 件完了 ・ 全 {len(rows):,} 件")
            batch,token = fleet.phase(p,spec,rows)
            active = self.active_plan == plan
            uncertain = [str(r["n"]) for r in rows if r["status"] in ("unknown", "running")]
            footer.set("実行中   " + self.status.get() if self.active_plan == plan else
                       "実行結果が未確認です。「対象ごとの状態」で該当する行を確認してください。" if uncertain else
                       f"次の承認範囲   {batch[0]['n']} ～ {batch[-1]['n']} 件目の未実行 {len(batch)} 件" if token else
                       "   ".join(f"{STATE.get(k,k)} {v} 件" for k,v in counts.items())+
                       ("   /   停止済み" if p["stop"] else ""))
            approve.state(["!disabled"] if token and not self.busy else ["disabled"])
            stop_button.state(["!disabled"] if token and not self.busy else ["disabled"])
            previous = targets.selection()
            clear(targets)
            for r in rows:
                state = "実行中" if active and r["status"] == "running" else STATE.get(r["status"],r["status"])
                targets.insert("","end",iid=str(r["n"]),values=(r["n"],state,
                              json.loads(r["target"])["id"],r["error"] or ""))
            if uncertain and not active:
                guidance.set(f"結果未確認 {len(uncertain)} 件。対象のDBやAzureで反映状況を調べてから、確認結果を記録してください。")
                verify_bar.pack(before=targets.master, fill="x", pady=(0,6))
                item = previous[0] if previous and previous[0] in uncertain else uncertain[0]
                targets.selection_set(item)
                targets.see(item)
                notebook.select(target_tab)
            else:
                verify_bar.pack_forget()
                if previous and targets.exists(previous[0]):
                    targets.selection_set(previous)
            clear(events)
            for r in self.db.execute("SELECT * FROM events WHERE plan=? ORDER BY rowid DESC",(plan,)):
                events.insert("","end",values=(local_time(r["time"]),r["operator"],r["n"] or "",
                                              EVENT_NAMES.get(r["event"],r["event"]),r["detail"]))
            render_results()
            self.history()
        def execute():
            p,s,rows = fleet.load(self.db,plan,self.scope)
            batch,token = fleet.phase(p,s,rows)
            if not token or self.busy:
                refresh()
                return
            if s["action"] == "scale":
                before, after = first["sku"], s["sku"]
                impact = f"共有容量の変更が所属DB {len(s['members']):,} 件に影響します。" if "members" in s else "この単体DBに適用します。"
                msg = (f"接続先   {self.scope}\n変更対象   {resource_kind(first)}\n{first['id']}\n\n"
                       f"SKU   {before.get('name', '—')} → {after['name']}\n"
                       f"容量   {before.get('capacity', '—')} → {after['capacity']}\n\n{impact}\n実行しますか？")
            else:
                names = "\n".join(json.loads(r["target"])["id"] for r in batch[:4])
                groups = {fleet.resource_group_key(json.loads(r["target"])) for r in batch}
                concurrency = min(len(groups), s.get("parallel", 1))
                msg = (f"接続先   {self.scope}\n{ACTION[s['action']]}   {len(batch)} 件    最大 {concurrency} 件同時\n\n{names}\n"+
                       (f"ほか {len(batch)-4} 件\n" if len(batch)>4 else "")+
                       "\nこの範囲の実行を開始しますか？")
            if not messagebox.askyesno("先行・バッチ実行の承認",msg,parent=win,default="no"):
                return
            scope,api = self.scope,self.api
            cancellation = SqlCancellation() if s["action"] in ("sql","index") else None
            def work():
                with closing(fleet.store(self.directory)) as worker_db:
                    args = SimpleNamespace(plan=plan,approve=token)
                    fleet.run(worker_db,api,scope,self.directory,args,
                              lambda msg:self.events.put(("progress",None,msg)), cancellation)
            self.active_plan = plan
            self.sql_cancel = cancellation
            self.start(f"{ACTION[s['action']]} を実行中（今回 {len(batch):,} 件）",work,lambda _: refresh(),refresh)
            refresh()
        def stop():
            self.stop_plan(plan, win)
            refresh()
        def export(csv_format):
            if self.busy:
                raise ValueError("実行中の処理が完了してから保存してください")
            filename = filedialog.asksaveasfilename(parent=win,initialfile=plan+(".csv" if csv_format else ".jsonl"),
                                                    confirmoverwrite=False)
            if filename:
                args = SimpleNamespace(plan=plan,csv=csv_format,out=Path(filename))
                scope = self.scope
                def write():
                    with closing(fleet.store(self.directory)) as db:
                        fleet.export(db,args,scope)
                self.start("実行結果をファイルに保存中",write,lambda _: self.status.set("結果を保存しました   "+filename))
        def reconcile():
            selection = targets.selection()
            if not selection or self.busy:
                return
            n = int(selection[0])
            row = self.db.execute("SELECT target,status FROM tasks WHERE plan=? AND n=?", (plan,n)).fetchone()
            if row["status"] not in ("running","unknown"):
                refresh()
                return
            target = json.loads(row["target"])
            form, panel = dialog(win, "中断した処理の確認結果", "730x510")
            ttk.Label(panel,text=f"確認対象   {target['server']} / {target['name']}",font=(FONT,13,"bold")).pack(anchor="w")
            ttk.Label(panel,text=target["id"],wraplength=pixels(form,650)).pack(anchor="w")
            example = {"scale":"Azureで現在のSKU・容量を確認します。", "index":"作業ログや監視記録で再構築の完了を確認します。",
                       "sql":"例えば列追加なら、対象DBで列名・型が計画どおりか確認します。"}[spec["action"]]
            ttk.Label(panel,text="通信切断などでツールが完了を確認できなかった対象です。" + example,
                      wraplength=pixels(form,650)).pack(anchor="w",pady=8)
            observed = tk.StringVar(form)
            for value, label in (("applied","すべて適用された"),("not-applied","適用されていない"),("partial","一部だけ適用された")):
                ttk.Radiobutton(panel,text=label,variable=observed,value=value).pack(anchor="w")
            ttk.Label(panel,text="確認した内容・根拠").pack(anchor="w",pady=(8,0))
            note = tk.StringVar(form)
            ttk.Entry(panel,textvariable=note).pack(fill="x")
            ttk.Label(panel,text="ここで保存するのは確認の記録です。保存するとこの計画は終了します。残作業は新しい計画で実行してください。"
                      "判断できない場合は、閉じて後から記録できます。",wraplength=pixels(form,650)).pack(anchor="w",pady=8)
            def close_form():
                form.destroy()
                win.grab_set()
            def record_result():
                fleet.resolve(self.db,self.directory,plan,n,observed.get(),note.get())
                close_form()
                refresh()
            buttons = ttk.Frame(panel)
            buttons.pack(fill="x")
            save = button(buttons,"確認結果を保存",record_result,True)
            save.state(["disabled"])
            def validate(*_):
                save.state(["!disabled"] if observed.get() and note.get().strip() else ["disabled"])
            observed.trace_add("write",validate)
            note.trace_add("write",validate)
            button(buttons,"閉じる",close_form)
            form.protocol("WM_DELETE_WINDOW",close_form)
        approve = button(bar,"内容を確認して実行",execute,True)
        stop_button = button(bar,"未開始分を停止",stop)
        button(bar,"更新",refresh)
        verify = button(verify_bar,"確認結果を記録",reconcile)
        targets.bind("<<TreeviewSelect>>", lambda _: verify.state(["!disabled"] if targets.selection()
                     and targets.set(targets.selection()[0],1) == "結果未確認" and not self.busy else ["disabled"]))
        button(bar,"CSV 保存",lambda:export(True))
        button(bar,"JSONL 保存",lambda:export(False))
        refresh()

    def inspect_result(self, view):
        selected = view.selection()
        if selected:
            item = view.item(selected[0])
            win,body = dialog(view.winfo_toplevel(),"結果の詳細","760x340")
            text_box(body,"\n\n".join(map(str,[*item["tags"],*item["values"]])),readonly=True)


def launch():
    root = create_root()
    if "--self-test" in sys.argv:
        root.withdraw()
        import pyodbc
        from azure.identity import InteractiveBrowserCredential
        from providers import cli_json
        import requests
        with tempfile.TemporaryDirectory() as tmp:
            app = Console(root,Path(tmp))
            try:
                if len(app.resources.get_children()) != 1033:
                    raise RuntimeError("デモ台帳を読み込めません")
                if cli_json('["本番"]'.encode("cp932")) != ["本番"]:
                    raise RuntimeError("日本語の Azure CLI 出力を読み込めません")
                pyodbc.drivers()
                InteractiveBrowserCredential().close()
                requests.Session().close()
                root.update_idletasks()
            finally:
                app.db.close()
                root.destroy()
        return
    directory = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SqlFleet"
    root.report_callback_exception = lambda _,error,tb: messagebox.showerror("操作を確認してください",str(error),parent=root)
    Console(root,directory)
    root.mainloop()


if __name__ == "__main__":
    launch()
