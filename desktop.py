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
from providers import Azure, Demo, METRICS, SqlCancellation, azure_id, browser_subscriptions, cli_subscriptions, read_cancel

NAVY = "#172d48"
TEAL = "#006e70"
MUTED = "#526576"
BG = "#f3f6f8"
FONT = "Yu Gothic UI"
RESOURCE_COLUMNS = ("リソース名", "種別", "論理サーバー", "所属プール", "SKU", "容量", "状態")
ALL_SERVERS = "すべてのサーバー"
ACTION = {"sql": "SQL・DDL", "index": "インデックス保守", "scale": "リソース調整"}
INDEX_METHODS = {"再編成（REORGANIZE）": "reorganize", "再構築（REBUILD）": "rebuild"}


def action_name(spec):
    if spec.get("diagnosed_indexes"):
        return "診断結果からのインデックス保守"
    if spec["action"] == "index":
        return "インデックス再編成" if spec.get("index_method") == "reorganize" else "インデックス再構築"
    return ACTION[spec["action"]]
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


def enable(widget, allowed):
    widget.state(["!disabled"] if allowed else ["disabled"])


def watch_values(widget, variables, update):
    traces = [(var, var.trace_add("write", lambda *_: update())) for var in variables]
    def disconnect(event):
        if event.widget == widget:
            for var, trace in traces:
                var.trace_remove("write", trace)
    widget.bind("<Destroy>", disconnect, add="+")
    update()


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


class IndexPicker(ttk.Frame):
    def __init__(self, parent, app, canary):
        super().__init__(parent)
        self.app = app
        self.canary = canary
        self.requested_db = None
        self.rows = []
        self.last_diagnosis = None
        self.search = tk.StringVar(self)
        self.caption = tk.StringVar(self)
        bar = ttk.Frame(self)
        bar.pack(fill="x")
        ttk.Label(bar, text="絞り込み").pack(side="left")
        ttk.Entry(bar, textvariable=self.search, width=24).pack(side="left", padx=(5, 12))
        reload_button = button(bar, "候補を再取得", self.load)
        app.watch_busy(reload_button, lambda: enable(reload_button, not app.busy))
        ttk.Label(self, textvariable=self.caption, foreground=MUTED, wraplength=pixels(self, 760)).pack(anchor="w")
        self.view = tree(self, ["スキーマ", "テーブル", "インデックス"], [150, 245, 350], multi=True)
        self.view.configure(height=4)
        def select_visible(_=None):
            self.view.selection_set(self.view.get_children())
            return "break"
        self.view.bind("<Control-a>", select_visible)
        diag = button(bar, "選択した1件を診断…", self.diagnose)
        previous = button(bar, "診断結果", self.show_diagnosis)
        def controls(*_):
            selection = self.view.selection()
            enable(diag, len(selection) == 1 and not app.busy)
            enable(previous, len(selection) == 1 and self.last_diagnosis and self.last_diagnosis[:2] ==
                   (self.canary.get(), self.selection()) and not app.busy)
        self.view.bind("<<TreeviewSelect>>", controls)
        self.bind("<<DiagnosisChanged>>", controls)
        app.watch_busy(diag, controls)
        watch_values(self, (self.search,), self.filter)

    def filter(self):
        clear(self.view)
        text = self.search.get().strip().casefold()
        for n, row in enumerate(self.rows):
            if not text or any(text in name.casefold() for name in row):
                self.view.insert("", "end", iid=str(n), values=row)
        target = self.app.by_id[self.canary.get()]
        prefix = f"取得元   {target['server']} / {target['name']}"
        if self.rows:
            self.caption.set(f"{prefix}　表示 {len(self.view.get_children()):,} / {len(self.rows):,} 件")
        else:
            self.caption.set(prefix)
        self.event_generate("<<IndexSelectionChanged>>")

    def reset(self):
        self.requested_db = None
        self.rows = []
        self.last_diagnosis = None
        self.filter()

    def load(self):
        if self.app.busy:
            return
        rid = self.canary.get()
        api, target = self.app.api, self.app.by_id[rid]
        self.reset()
        self.requested_db = rid
        def loaded(rows):
            if self.winfo_exists() and rid == self.canary.get():
                self.rows = rows
                self.filter()
                if not rows:
                    self.caption.set(f"{target['server']} / {target['name']} に参照できる対象インデックスがありません。")
        self.app.start(f"{target['name']} のインデックス候補を取得中",
                       lambda: api.list_indexes(target), loaded, cancellable_read=True)

    def selection(self):
        selection = self.view.selection()
        if not selection or self.canary.get() != self.requested_db:
            if not self.rows:
                raise ValueError("候補がない場合は取得元DB・参照権限を確認し、「候補を再取得」を押してください。")
            raise ValueError("対象のインデックスを一覧から1件選んでください。")
        if len(selection) != 1:
            raise ValueError("複数選択時は「選択済みDBで一括診断…」を押してください。")
        return self.rows[int(selection[0])]

    def diagnose(self):
        if self.app.busy or not self.view.selection():
            return
        rid, names = self.canary.get(), self.selection()
        target, api = self.app.by_id[rid], self.app.api
        label = " / ".join(names)
        scope = f"{target['server']} / {target['name']}\n{label}"
        warning = (f"{scope}\n\nこのDBの選択インデックス1件を、全パーティションにわたって読み取ります。"
                   "SAMPLED 診断はディスクI/OとCPUを消費し、小さいインデックスでは全ページを読むことがあります。"
                   "本番では負荷の低い時間帯に実行してください。\n\n診断SQLを実行しますか？")
        if isinstance(api, Demo):
            warning = "デモ環境では模擬値を表示します。\n\n" + warning
        if not messagebox.askyesno("診断の対象と負荷を確認", warning, parent=self.winfo_toplevel(), default="no"):
            return
        def loaded(data):
            if self.winfo_exists() and self.canary.get() == rid:
                self.last_diagnosis = (rid, names, data, datetime.now().strftime("%Y/%m/%d %H:%M:%S"))
                self.event_generate("<<DiagnosisChanged>>")
                self.show_diagnosis()
        self.app.start(f"{target['name']} の選択インデックス1件を診断中",
                       lambda: api.diagnose_index(target, names), loaded, cancellable_read=True)

    def show_diagnosis(self):
        if not self.last_diagnosis:
            return
        rid, names, data, measured = self.last_diagnosis
        target = self.app.by_id[rid]
        owner = self.winfo_toplevel()
        win, body = dialog(owner, "インデックス診断結果", "760x460")
        advice, reason = data.advice()
        ttk.Label(body, text=advice, font=(FONT,15,"bold"), foreground=TEAL).pack(anchor="w")
        ttk.Label(body, text=reason, wraplength=pixels(win,680)).pack(anchor="w",pady=(4,10))
        def percent(value):
            return "未取得" if value is None else f"{value:.1f}%"
        source = "デモ模擬値" if isinstance(self.app.api, Demo) else "SAMPLED・リーフページの加重平均"
        details = (f"{target['server']} / {target['name']}　 {' / '.join(names)}\n"
                   f"{measured}　 {source}\n\n"
                   f"ページ数 {data.pages:,}　 断片化 {percent(data.fragmentation)}　 ページ密度 {percent(data.density)}\n"
                   f"フィルファクター {data.fill_factor or 100}%　 ページロック {'許可' if data.page_locks else '無効'}\n"
                   f"使用統計の累積スキャン回数 {data.scans if data.scans is not None else '記録なし'}\n\n"
                   "推奨はこのDBの測定値に基づく目安です。スキャン回数は統計のリセット後の累積です。"
                   "複数DBの計画では他のDBの負荷・利用状況も確認してください。")
        ttk.Label(body, text=details,wraplength=pixels(win,680)).pack(anchor="w")
        def close():
            win.destroy()
            owner.grab_set()
        ttk.Button(body, text="計画に戻る", command=close).pack(anchor="w",pady=12)
        win.protocol("WM_DELETE_WINDOW",close)


class Console:
    def __init__(self, root, directory):
        self.root = root
        self.directory = directory
        self.db = fleet.store(directory)
        self.scope = None
        self.api = None
        self.catalog = []
        self.by_id = {}
        self.busy_flag = tk.BooleanVar(value=False)
        self.active_plan = None
        self.sql_cancel = None
        self.activity_panels = []
        self.activity_text = tk.StringVar()
        self.events = queue.Queue()
        self.status = tk.StringVar(value="準備完了")
        self.context = tk.StringVar(value="未接続")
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
        muted_bg, muted_text = "#e6e9ec", "#596570"
        style.map("TButton", background=[("disabled", muted_bg), ("active", "#dbe7eb")],
                  foreground=[("disabled", muted_text)])
        style.map("Accent.TButton", background=[("disabled", muted_bg), ("active", "#00585b")],
                  foreground=[("disabled", muted_text), ("active","white")])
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
                  background=[("disabled", "#f1f2f3"), ("selected", TEAL), ("active", "#d7e6e9"), ("!selected", "#e6ecef")],
                  foreground=[("disabled", muted_text), ("selected", "white"), ("!selected", NAVY)],
                  font=[("selected", (FONT, 10, "bold")), ("!selected", (FONT, 10))])
        head = tk.Frame(root, bg=NAVY, padx=20, pady=11)
        head.pack(fill="x")
        tk.Label(head, text="Azure SQL メンテナンス", font=(FONT, 18, "bold"),
                 bg=NAVY, fg="white").pack(side="left")
        self.connect_button = ttk.Button(head, text="接続", command=self.connect)
        self.connect_button.pack(side="right")
        tk.Label(head, textvariable=self.context, bg=NAVY, fg="#cae5e9",
                 padx=12, font=(FONT, 10)).pack(side="right")
        foot = ttk.Frame(root, padding=(16, 6))
        foot.pack(side="bottom", fill="x")
        self.spinner = ttk.Progressbar(foot, mode="indeterminate", length=70)
        self.spinner.pack(side="right")
        ttk.Label(foot, textvariable=self.status).pack(side="left")
        self.workspace = ttk.Frame(root)
        self.workspace.pack(fill="both", expand=True, padx=16, pady=(14, 0))
        self.welcome = ttk.Label(self.workspace, text="右上の「接続」から接続先を選んでください。",
                                 font=(FONT, 14), anchor="center")
        self.welcome.pack(fill="both", expand=True)
        self.tabs = ttk.Notebook(self.workspace)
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
        self.reload_button = ttk.Button(servers, text="再取得", command=self.refresh)
        self.reload_button.pack(side="right")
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
        self.select_all = button(left_bar, "表示中を全選択", lambda: self.resources.selection_set(self.resources.get_children()))
        self.add_button = button(left_bar, "対象に追加 →", self.add_targets, True)
        self.graph_button = button(left_bar, "負荷グラフ", self.metrics)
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
                          if len(self.targets.selection()) == 1 and self.targets.identify_row(e.y) else None)
        for column in range(len(RESOURCE_COLUMNS)):
            self.resources.heading(column, command=lambda c=column: self.sort_resources(c))
        self.resources.bind("<<TreeviewSelect>>", lambda _: self.selection_count())
        self.resources.bind("<Double-1>", lambda e: self.metrics()
                            if len(self.resources.selection()) == 1 and self.resources.identify_row(e.y) else None)
        bar = ttk.Frame(hist)
        bar.pack(side="bottom", fill="x", pady=(8, 0))
        self.history_hint = tk.StringVar()
        ttk.Label(hist, textvariable=self.history_hint).pack(anchor="w", pady=(0, 8))
        self.open_button = button(bar, "選んだ計画を開く", self.open_selected, True)
        button(bar, "履歴を更新", self.history)
        self.jobs = tree(hist, ["操作","先行対象（サーバー / 名前）","総数","完了","状態","作成日時","有効期限","計画 ID"],
                         [150,230,60,60,155,115,115,165])
        self.jobs.bind("<<TreeviewSelect>>", lambda _: enable(self.open_button, self.jobs.selection()))
        self.jobs.bind("<Double-1>", lambda e: self.open_selected() if self.jobs.identify_row(e.y) else None)
        root.protocol("WM_DELETE_WINDOW", self.close)
        enable(self.open_button, False)
        def main_actions():
            enable(self.connect_button, not self.busy)
            enable(self.reload_button, self.api is not None and not self.busy)
            self.selection_count()
            self.update_targets()
        self.watch_busy(root, main_actions)
        root.after(100, self.dispatch)

    @property
    def busy(self):
        return self.busy_flag.get()

    def watch_busy(self, widget, update):
        watch_values(widget, (self.busy_flag,), update)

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
                enable(interrupt, counts.get("running") and not self.sql_cancel.requested.is_set())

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
        self.busy_flag.set(True)
        self.operation = label
        self.started_at = time.monotonic()
        self.cancel_read = threading.Event() if cancellable_read else None
        cancel_event = self.cancel_read
        self.status.set(label)
        self.spinner.start()
        containers = [(self.root, self.workspace)]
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
                if kind == "diagnosis-progress":
                    self.operation = "一括診断中　" + data
                    self.update_activity()
                    continue
                stopped = self.active_plan and self.db.execute("SELECT stop FROM plans WHERE id=?", (self.active_plan,)).fetchone()[0]
                cancelled = self.cancel_read is not None and self.cancel_read.is_set()
                sql_interrupted = self.sql_cancel and self.sql_cancel.requested.is_set()
                for panel, _, _ in self.activity_panels:
                    if panel.winfo_exists():
                        panel.destroy()
                self.activity_panels.clear()
                self.spinner.stop()
                self.active_plan = None
                self.sql_cancel = None
                self.busy_flag.set(False)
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
        first_connection = self.api is None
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
        if first_connection:
            self.welcome.destroy()
            self.tabs.pack(fill="both", expand=True)
            self.connect_button.configure(text="接続先を変更")
            enable(self.reload_button, not self.busy)
            self.status.set("接続しました")

    def refresh(self):
        if self.api is None:
            return
        self.start("台帳を取得しています", self.api.inventory, lambda catalog: self.install(self.scope,self.api,catalog), cancellable_read=True)

    def connect_demo(self):
        api = Demo("demo", self.directory)
        self.install("demo", api, api.inventory())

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
            def update_choice(*_):
                enable(accept, view.selection() and not self.busy)
            self.watch_busy(accept, update_choice)
            view.bind("<<TreeviewSelect>>",update_choice)
            view.bind("<Double-1>",lambda e: select() if view.identify_row(e.y) else None)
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
            self.connect_demo()
            win.destroy()

        ttk.Label(body,text="Azure に接続",font=(FONT,15,"bold")).pack(anchor="w",pady=(0,6))
        ttk.Label(body,text="Azure CLI でサインインすると、アクセスできる接続先を自動取得します。").pack(anchor="w")
        actions = ttk.Frame(body)
        actions.pack(fill="x",pady=8)
        login = button(actions,"Azure にログイン",lambda: discover("login"),True)
        cached = button(actions,"Azure CLI のログインを使用",lambda: discover("cached"))
        demo_button = button(actions,"デモに接続",demo)
        ttk.Separator(body).pack(fill="x",pady=10)
        ttk.Label(body,text="組織の登録済みアプリで接続",font=(FONT,11,"bold")).pack(anchor="w")
        for label, var in (("アプリのクライアント ID",client),("テナント ID（シングルテナントアプリ・ゲスト接続で必要な場合）",hint)):
            ttk.Label(body,text=label).pack(anchor="w",pady=(6,0))
            ttk.Entry(body,textvariable=var).pack(fill="x")
        browser_bar = ttk.Frame(body)
        browser_bar.pack(fill="x",pady=6)
        browser = button(browser_bar,"登録済みアプリでサインイン",lambda: discover("browser"))
        why = tk.StringVar(win)
        ttk.Label(browser_bar, textvariable=why, foreground=MUTED, wraplength=pixels(win, 430)).pack(side="left")
        def sign_in_actions(*_):
            for control in (login, cached, demo_button):
                enable(control, not self.busy)
            reason = ""
            try:
                azure_id(client.get(), "クライアント ID")
                if hint.get().strip():
                    azure_id(hint.get(), "テナント ID")
            except ValueError as exc:
                reason = str(exc)
            why.set("接続処理が終わるまでお待ちください。" if self.busy else reason)
            enable(browser, not self.busy and not reason)
        watch_values(browser, (self.busy_flag, client, hint), sign_in_actions)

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
        total = len(self.resources.get_children())
        hint = "　グラフは1件選択" if count > 1 else ""
        self.count.set(f"候補 {total:,} 件   /   選択 {count:,} 件{hint}")
        enable(self.select_all, count < total)
        enable(self.graph_button, count == 1 and not self.busy)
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
        unidentified = any(self.by_id[rid]["kind"] == "db" and not self.by_id[rid]["uid"] for rid in ids)
        enable(self.plan_button, allowed and not self.busy and not unidentified)
        if self.busy:
            hint = "処理が終わると、計画作成と負荷グラフを開けます。"
        elif unidentified:
            hint = "固有IDを取得できないDBがあります。台帳を再取得するか、そのDBを対象から外してください。"
        elif not ids:
            hint = "左で1件選ぶと負荷グラフを開けます。計画に含める行は「対象に追加 →」で右へ移します。"
        elif pools and len(ids) > 1:
            hint = "プールの調整は対象をプール1件にしてください。SQL・インデックス保守はDBだけを対象にできます。"
        elif len(ids) == 1 and pools:
            hint = "このプールの共有容量を調整できます。変更は所属する全DBに影響します。"
        elif len(ids) == 1 and not self.by_id[ids[0]]["pool"]:
            hint = "この単体DBで SQL・インデックス保守・リソース調整を計画できます。"
        else:
            hint = "選択済みDBで SQL・インデックス保守を計画できます。容量の調整は単体DBまたはプール1件を選んでください。"
        self.target_hint.set(hint)

    def metrics(self, view=None):
        if self.busy:
            return
        selected = [self.by_id[rid] for rid in (view or self.resources).selection()]
        if len(selected) != 1:
            raise ValueError("グラフを表示するリソースを 1 件選択してください")
        resource = selected[0]
        win, body = dialog(self.root, "リソース負荷", "850x510")
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        ids = [resource["id"]] + ([resource["pool"]] if resource["pool"] else [])
        choice, period = tk.StringVar(value=ids[0]), tk.StringVar(value="60")
        resource_choice = ttk.Combobox(toolbar, values=ids, textvariable=choice, state="readonly", width=48)
        resource_choice.pack(side="left")
        period_choice = ttk.Combobox(toolbar, values=("15","60","1440"), textvariable=period, state="readonly", width=6)
        period_choice.pack(side="left")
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
        display = button(toolbar,"表示",fetch,True)
        def graph_actions():
            enable(resource_choice, len(ids) > 1 and not self.busy)
            enable(period_choice, not self.busy)
            enable(display, not self.busy)
        self.watch_busy(display, graph_actions)
        canvas.bind("<Configure>",draw)
        fetch()

    def bulk_diagnosis(self, owner, targets, names, save):
        if self.busy or not names:
            return
        win, body = dialog(owner, "一括診断の対象と負荷を確認", "840x570")
        total = len(targets) * len(names)
        ttk.Label(body, text=f"{len(targets):,} DB × {len(names):,} インデックス　計 {total:,} 件",
                  font=(FONT, 14, "bold")).pack(anchor="w")
        ttk.Label(body, text="各DBの同名インデックスを1件ずつ順番に診断します。SAMPLED は全パーティションを対象にし、"
                  "小さいインデックスでは全ページを読み取る場合があります。DBと所属プールのI/O・CPUを消費します。"
                  "負荷の低い時間帯に実行してください。",wraplength=pixels(win,760)).pack(anchor="w",pady=6)
        foot = ttk.Frame(body)
        foot.pack(side="bottom",fill="x")
        def close():
            if self.busy and self.cancel_read:
                self.cancel_read.set()
            win.destroy()
            if owner.winfo_exists():
                owner.grab_set()
        cancel = button(foot,"戻る",close)
        def run():
            api = self.api
            def finished(rows):
                if win.winfo_exists():
                    win.destroy()
                    self.bulk_results(owner, rows, save)
            self.start("一括診断を開始しています",
                       lambda: fleet.diagnose_indexes(api, targets, names,
                              lambda msg: self.events.put(("diagnosis-progress",None,msg))),
                       finished, cancellable_read=True)
        submit = button(foot,"診断SQLを実行",run,True)
        self.watch_busy(submit,lambda: enable(submit, not self.busy))
        text_box(body, "対象DB\n" + "\n".join(r["id"] for r in targets) +
                 "\n\n対象インデックス（スキーマ / テーブル / 名前）\n" + "\n".join(" / ".join(n) for n in names),
                 readonly=True)
        cancel.focus_set()
        win.protocol("WM_DELETE_WINDOW",close)

    def bulk_results(self, owner, rows, save):
        win, body = dialog(owner, "一括診断の結果", "1060x610")
        mock = "（デモ模擬値）" if isinstance(self.api, Demo) else ""
        ttk.Label(body,text=f"診断結果 {len(rows):,} 件{mock}",font=(FONT,14,"bold")).pack(anchor="w")
        ttk.Label(body,text="推奨を確認し、計画に含める行を選びます。個別の追加・除外は行をダブルクリック、またはスペースキー。"
                  ).pack(anchor="w",pady=(3,6))
        bar = ttk.Frame(body)
        bar.pack(fill="x")
        bottom = ttk.Frame(body)
        bottom.pack(side="bottom",fill="x",pady=4)
        detail = tk.StringVar(win)
        ttk.Label(body,textvariable=detail,wraplength=pixels(win,960)).pack(side="bottom",anchor="w",pady=4)
        view = tree(body,["計画","サーバー / DB","スキーマ / テーブル / インデックス","判断","ページ","断片化","密度"],
                    [55,235,270,120,80,75,75])
        chosen = set()
        methods = [r.method() for r in rows]
        labels = {"reorganize":"再編成","rebuild":"再構築"}
        count = tk.StringVar(win)
        def refresh():
            totals = Counter(methods[i] for i in chosen)
            first = rows[min(chosen)] if chosen else None
            lead = f"　先行 {first.target['server']} / {first.target['name']} / {first.names[-1]}" if first else ""
            count.set(f"再編成 {totals['reorganize']:,} 件　再構築 {totals['rebuild']:,} 件{lead}")
            enable(submit, chosen)
            enable(reset, chosen)
        def mark(indices, include):
            for i in indices:
                if methods[i] in labels:
                    if include:
                        chosen.add(i)
                    else:
                        chosen.discard(i)
                    view.set(str(i),0,"対象" if include else "—")
            refresh()
        for method,label in labels.items():
            candidates = [i for i,m in enumerate(methods) if m == method]
            control = button(bar,f"{label}候補を追加（{len(candidates):,}）",lambda ids=candidates: mark(ids,True))
            enable(control,candidates)
        reset = button(bar,"全解除",lambda:mark(sorted(chosen),False))
        def toggle(_=None):
            if view.selection():
                i = int(view.selection()[0])
                mark([i],i not in chosen)
        def explain(_):
            if view.selection():
                r = rows[int(view.selection()[0])]
                reason = r.data.advice()[1] if r.data else r.error
                detail.set(f"{r.target['server']} / {r.target['name']}　{' / '.join(r.names)}　{local_time(r.measured)}\n{reason}")
        def close():
            win.destroy()
            owner.grab_set()
        def submit_selection():
            if chosen:
                save([rows[i] for i in sorted(chosen)])
        submit = button(bottom,"選んだ対象で計画を保存して確認",submit_selection,True)
        button(bottom,"閉じる",close)
        ttk.Label(bottom,textvariable=count,wraplength=pixels(win,580)).pack(side="left",padx=8)
        def pct(value):
            return "—" if value is None else f"{value:.1f}%"
        for i,r in enumerate(rows):
            d = r.data
            view.insert("","end",iid=str(i), values=("—",f"{r.target['server']} / {r.target['name']}",
                        " / ".join(r.names), d.advice()[0] if d else "診断失敗", f"{d.pages:,}" if d else "—",
                        pct(d.fragmentation) if d else "—",pct(d.density) if d else "—"))
        view.bind("<<TreeviewSelect>>",explain)
        view.bind("<Double-1>",lambda e: toggle() if view.identify_region(e.x,e.y) in ("cell","tree") else None)
        view.bind("<space>",toggle)
        refresh()
        if rows:
            view.selection_set("0")
        win.protocol("WM_DELETE_WINDOW",close)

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
        canary_box = ttk.Combobox(body,textvariable=canary,values=ids,state="readonly")
        canary_box.pack(fill="x",pady=(0,6))
        self.watch_busy(canary_box, lambda: enable(canary_box, len(ids) > 1 and not self.busy))
        bottom = ttk.Frame(body)
        bottom.pack(side="bottom",fill="x")
        options = ttk.Frame(body)
        options.pack(side="bottom",fill="x",pady=8)
        db_options = ttk.Frame(options)
        db_options.pack(side="left")
        batch = entry(db_options,"バッチ件数","20",12)
        parallel = entry(db_options,"最大同時 DB 数",str(fleet.DEFAULT_PARALLEL),12)
        ceiling = entry(db_options,"負荷上限 (%)","80",12)
        timeout = entry(db_options,"SQL タイムアウト (秒)","120",17)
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
        ttk.Label(pages["index"],text="先行DBの一覧で選択します（Ctrl・Shiftで複数、Ctrl+Aで表示中を全選択）。一括診断では選択済みDBごとに判定します。",
                  wraplength=pixels(win,760)).pack(anchor="w",pady=(0,4))
        methods = ttk.Frame(pages["index"])
        methods.pack(side="bottom", fill="x", pady=4)
        ttk.Label(methods,text="1件選択時の手動設定").pack(side="left")
        method = tk.StringVar(win,value="見送り（診断のみ）")
        method_box = ttk.Combobox(methods,state="readonly",textvariable=method,
                                  values=("見送り（診断のみ）",*INDEX_METHODS),width=23)
        method_box.pack(side="left",padx=6)
        picker = IndexPicker(pages["index"], self, canary)
        picker.pack(fill="both",expand=True)
        def bulk():
            parameters([])
            targets = [self.by_id[rid] for rid in dict.fromkeys([canary.get(), *ids])]
            names = [picker.rows[int(i)] for i in picker.view.selection()]
            self.bulk_diagnosis(win,targets,names,save)
        bulk_button = button(methods,"選択済みDBで一括診断…",bulk)
        def index_controls():
            selected = picker.view.selection()
            enable(bulk_button, selected and not self.busy)
            enable(method_box, len(selected) == 1 and not self.busy)
        self.watch_busy(bulk_button,index_controls)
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
            actions.tab(pages["scale"], state="disabled", text="リソース調整（単体DB・プール1件）")
        checks = ttk.Frame(body)
        checks.pack(fill="x")
        ttk.Label(checks,text="SQL・インデックス保守の事前条件（任意）　成立時に数値 1 を返す SELECT").pack(anchor="w")
        check = text_box(checks,height=2)
        parser = fleet.parser()
        def number(var, label, maximum):
            try:
                value = int(var.get())
                if 1 <= value <= maximum:
                    return value
            except ValueError:
                pass
            raise ValueError(f"{label}は1～{maximum}の整数を入力してください。")
        def parameters(findings=None):
            action = list(ACTION)[actions.index("current")]
            args = parser.parse_args(["plan",action])
            args.id, args.canary = ids, canary.get()
            args.hours = number(hours,"計画の有効時間",48)
            if action == "scale":
                args.sku = sku.get().strip()
                if not args.sku:
                    raise ValueError("変更後のSKU名を入力してください。")
                args.capacity = number(capacity,"変更後の容量",100000)
                if args.sku == sku_info.get("name") and args.capacity == sku_info.get("capacity"):
                    raise ValueError("現在と同じ設定です。変更後のSKU名または容量を入力してください。")
            else:
                args.batch = number(batch,"バッチ件数",fleet.MAX_BATCH)
                args.parallel = number(parallel,"最大同時DB数",fleet.MAX_PARALLEL)
                args.ceiling = number(ceiling,"負荷上限",100)
                args.timeout = number(timeout,"SQLタイムアウト",3600)
                args.check_text = check.get("1.0","end-1c").strip()
                if args.check_text:
                    fleet.validate_script(args.check_text)
                if action == "sql":
                    args.sql_text = sql.get("1.0","end-1c").strip()
                    if not args.sql_text:
                        raise ValueError("実行するSQLを入力してください。")
                    fleet.validate_script(args.sql_text)
                elif findings is not None:
                    args.index_findings = findings
                    if findings:
                        args.id = list(dict.fromkeys(r.target["id"] for r in findings))
                        args.canary = args.id[0]
                else:
                    args.schema,args.table,args.index = picker.selection()
                    if method.get() not in INDEX_METHODS:
                        raise ValueError("診断のみで終了できます。保守計画を保存する場合は操作を選んでください。")
                    args.index_method = INDEX_METHODS[method.get()]
                    if (args.index_method == "reorganize" and picker.last_diagnosis and
                            picker.last_diagnosis[:2] == (canary.get(),picker.selection()) and not picker.last_diagnosis[2].page_locks):
                        raise ValueError("診断したインデックスはページロックが無効のため再編成できません。")
                    args.index_from_catalog = True
                    fleet.rebuild_sql(args.schema,args.table,args.index,args.index_method)
            return args
        def save(findings=None):
            args = parameters(findings)
            plan = fleet.create(self.db,self.api,self.scope,args,self.catalog)
            win.destroy()
            self.tabs.select(1)
            self.history()
            self.jobs.selection_set(plan)
            self.details(plan)
        save_button = button(bottom,"計画を保存して確認",save,True)
        button(bottom,"閉じる",win.destroy)
        reason = tk.StringVar(win)
        ttk.Label(bottom,textvariable=reason,foreground=MUTED,wraplength=pixels(win,500)).pack(side="left")
        def validate(*_):
            if self.busy:
                reason.set("取得が終わると計画を保存できます。")
                enable(save_button,False)
                return
            try:
                parameters()
            except ValueError as exc:
                reason.set(str(exc))
                enable(save_button,False)
            else:
                reason.set("保存すると、対象と操作内容を確認できます。")
                enable(save_button,True)
        def mode_changed(*_):
            if actions.select() == str(pages["scale"]):
                db_options.pack_forget()
                checks.pack_forget()
            elif not db_options.winfo_manager():
                db_options.pack(side="left",before=options.winfo_children()[-1])
                checks.pack(fill="x")
            if actions.select() == str(pages["index"]) and picker.requested_db != canary.get():
                picker.load()
            validate()
        def source_changed():
            method.set("見送り（診断のみ）")
            picker.reset()
            mode_changed()
        fields = (batch, parallel, ceiling, timeout, hours, method, self.busy_flag)
        if can_scale:
            fields += (sku, capacity)
        watch_values(save_button, fields, validate)
        def text_changed(e):
            if e.widget.edit_modified():
                e.widget.edit_modified(False)
                validate()
        for box in (sql,check):
            box.edit_modified(False)
            box.bind("<<Modified>>",text_changed)
        actions.bind("<<NotebookTabChanged>>",mode_changed)
        last_selection = None
        def selection_changed(*_):
            nonlocal last_selection
            selection = (canary.get(), picker.view.selection())
            index_controls()
            if selection != last_selection:
                last_selection = selection
                method.set("見送り（診断のみ）")
            validate()
        picker.view.bind("<<TreeviewSelect>>",selection_changed,add="+")
        picker.bind("<<IndexSelectionChanged>>",selection_changed)
        picker.bind("<<DiagnosisChanged>>",validate,add="+")
        if first["kind"] == "pool":
            actions.select(pages["scale"])
            for key in ("sql", "index"):
                actions.tab(pages[key], state="disabled", text=ACTION[key] + "（DB専用）")
        watch_values(win,(canary,),source_changed)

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
            self.jobs.insert("","end",iid=r["id"],values=(action_name(json.loads(r["spec"])),
                f"{target['server']} / {target['name']}",r["total"],r["done"],status,
                local_time(r["created"]),local_time(r["expires"]),r["id"]))
        if previous and self.jobs.exists(previous[0]):
            self.jobs.selection_set(previous[0])
        enable(self.open_button, self.jobs.selection())
        self.history_hint.set("計画を選んで開くと、次の実行対象と保存済みの結果を確認できます。" if self.jobs.get_children()
                              else "この接続先にはまだ計画がありません。「リソース台帳」で対象を追加し、計画を保存してください。")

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
        ttk.Label(body,textvariable=footer,foreground=MUTED,wraplength=pixels(win,880)).pack(side="bottom",anchor="w",pady=4)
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
                            "事前条件",spec.get("check") or "指定なし","実行 SQL"]
            if spec.get("diagnosed_indexes"):
                for row in rows:
                    target = json.loads(row["target"])
                    work = target["index_work"]
                    description.append(f"#{row['n']}　{target['server']} / {target['name']}　診断 {local_time(work['measured'])}\n{work['sql']}")
            else:
                description.append(spec["sql"])
        run_bar = ttk.Frame(tabs["操作内容"])
        run_bar.pack(side="bottom", fill="x")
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
        prev_button = button(result_bar,"前へ",lambda:page(-1))
        next_button = button(result_bar,"次へ",lambda:page(1))
        ttk.Label(result_bar,textvariable=pager).pack(side="left",padx=8)
        out = tree(result_frame,["DB / リソース","結果セット","行","結果"],[190,85,55,280])
        out.bind("<Double-1>", lambda _: self.inspect_result(out))
        events = tree(tabs["操作の記録"],["日時","端末ユーザー","順番","操作","詳細"],[145,135,60,140,470])
        def render_results():
            clear(out)
            start = (output_page.get()-1)*200
            enable(prev_button, start > 0)
            seen = 0
            records = []
            headers = {}
            query = "SELECT target,result,error FROM tasks WHERE plan=? AND (result IS NOT NULL OR error IS NOT NULL) ORDER BY n"
            for r in self.db.execute(query,(plan,)):
                resource = json.loads(r["target"])
                name = resource["id"]
                for i,s in enumerate(json.loads(r["result"] or "[]") or [{}],1):
                    vals = s.get("rows") or [None]
                    for j,val in enumerate(vals,1):
                        if seen >= start+200:
                            break
                        if seen >= start:
                            label = name.rsplit("/",1)[-1]
                            if "index_work" in resource:
                                op = resource["index_work"]
                                label = f"{resource['server']} / {label}　{op['schema']}.{op['table']}.{op['index']}　{op['index_method']}"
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
        version = None
        deadline = None
        def refresh():
            nonlocal version, deadline
            if not win.winfo_exists():
                self.history()
                return
            version = self.db.execute("PRAGMA data_version").fetchone()[0], self.db.total_changes
            p,spec,rows = fleet.load(self.db,plan,self.scope)
            counts = Counter(r["status"] for r in rows)
            title.set(f"{action_name(spec)}   /   {counts['done']:,} 件完了 ・ 全 {len(rows):,} 件")
            batch,token = fleet.phase(p,spec,rows)
            active = self.active_plan == plan
            uncertain = [str(r["n"]) for r in rows if r["status"] in ("unknown", "running")]
            blocker = fleet.unconfirmed_task(self.db,self.scope) if token and not self.busy else None
            deadline = p["expires"] if token else None
            has_results = bool(self.db.execute("""SELECT 1 FROM tasks WHERE plan=?
                AND (result IS NOT NULL OR error IS NOT NULL) LIMIT 1""", (plan,)).fetchone())
            if active:
                tip = "実行中です。今回の処理が終わると、次の対象を確認できます。"
            elif self.busy:
                tip = "進行中の処理が終わると操作できます。"
            elif uncertain:
                tip = "「対象ごとの状態」で結果未確認の行を選び、反映状況を確認してください。"
            elif counts["done"] == len(rows):
                tip = "全件完了しました。「実行結果」で結果の閲覧・保存ができます。"
            elif p["stop"]:
                tip = "この計画は終了しました。残っている対象を実行するには新しい計画を作成してください。"
            elif not token:
                tip = "計画の有効期限が過ぎました。実行するには新しい計画を作成してください。"
            elif blocker:
                tip = f"計画 {blocker[0]} の対象 #{blocker[1]} が結果未確認です。その計画を開いて確認結果を記録してください。"
            else:
                scope_label = "先行の1件" if batch[0]["n"] == 1 else f"次の{len(batch)}件"
                tip = f"「操作内容」で{scope_label}を確認して実行できます。最終確認で対象を表示します。"
            footer.set(tip)
            enable(approve, token and not self.busy and not blocker)
            stop_button.state(["!disabled"] if token and not self.busy else ["disabled"])
            notebook.tab(result_frame,state="normal" if has_results else "disabled",
                         text="実行結果" if has_results else "実行結果（0件）")
            for control in (csv_button,json_button):
                enable(control, has_results and not self.busy)
            previous = targets.selection()
            clear(targets)
            for r in rows:
                state = "実行中" if active and r["status"] == "running" else STATE.get(r["status"],r["status"])
                targets.insert("","end",iid=str(r["n"]),values=(r["n"],state,
                              fleet.task_label(json.loads(r["target"])),r["error"] or ""))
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
        def check_changes():
            current = self.db.execute("PRAGMA data_version").fetchone()[0], self.db.total_changes
            if not self.busy and (version != current or (deadline and deadline <= fleet.now().isoformat())):
                refresh()
            timer[0] = self.root.after(500, check_changes)
        def execute():
            p,s,rows = fleet.load(self.db,plan,self.scope)
            batch,token = fleet.phase(p,s,rows)
            if not token or self.busy or fleet.unconfirmed_task(self.db,self.scope):
                refresh()
                return
            if s["action"] == "scale":
                before, after = first["sku"], s["sku"]
                impact = f"共有容量の変更が所属DB {len(s['members']):,} 件に影響します。" if "members" in s else "この単体DBに適用します。"
                msg = (f"接続先   {self.scope}\n変更対象   {resource_kind(first)}\n{first['id']}\n\n"
                       f"SKU   {before.get('name', '—')} → {after['name']}\n"
                       f"容量   {before.get('capacity', '—')} → {after['capacity']}\n\n{impact}\n実行しますか？")
            else:
                names = "\n".join(fleet.task_label(json.loads(r["target"])) for r in batch[:4])
                groups = {fleet.resource_group_key(json.loads(r["target"])) for r in batch}
                concurrency = min(len(groups), s.get("parallel", 1))
                impact = ""
                if s.get("diagnosed_indexes"):
                    totals = Counter(json.loads(r["target"])["index_work"]["index_method"] for r in batch)
                    impact = (f"今回の再編成 {totals['reorganize']} 件・再構築 {totals['rebuild']} 件。I/Oとログを使用します。"
                              "再編成は中断時に完了した部分が残る場合があります。\n")
                elif s.get("index_method") == "reorganize":
                    impact = "再編成はI/O・ログを使用し、中断時は完了した部分が残る場合があります。\n"
                elif "dm_db_index_physical_stats" in s.get("sql","").casefold():
                    impact = "インデックス診断SQLは対象DBでページを読み取ります。全索引の調査はI/O負荷が高くなる場合があります。\n"
                msg = (f"接続先   {self.scope}\n{action_name(s)}   {len(batch)} 件    最大 {concurrency} 件同時\n\n{names}\n"+
                       (f"ほか {len(batch)-4} 件\n" if len(batch)>4 else "")+
                       impact + "\nこの範囲の実行を開始しますか？")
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
            def finish(*_):
                if not win.winfo_exists():
                    self.history()
            self.start(f"{action_name(s)} を実行中（今回 {len(batch):,} 件）",work,finish,finish)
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
            ttk.Label(panel,text=fleet.task_label(target),wraplength=pixels(form,650)).pack(anchor="w")
            example = {"scale":"Azureで現在のSKU・容量を確認します。", "index":"作業ログや監視記録でインデックス保守の完了を確認します。",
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
            watch_values(save,(observed,note),validate)
            button(buttons,"閉じる",close_form)
            form.protocol("WM_DELETE_WINDOW",close_form)
        approve = button(run_bar,"内容を確認して実行",execute,True)
        stop_button = button(run_bar,"未開始分を停止",stop)
        button(bar,"更新",refresh)
        verify = button(verify_bar,"確認結果を記録",reconcile)
        targets.bind("<<TreeviewSelect>>", lambda _: verify.state(["!disabled"] if targets.selection()
                     and targets.set(targets.selection()[0],1) == "結果未確認" and not self.busy else ["disabled"]))
        csv_button = button(result_bar,"CSV 保存",lambda:export(True))
        json_button = button(result_bar,"JSONL 保存",lambda:export(False))
        self.watch_busy(win, refresh)
        timer = [self.root.after(500, check_changes)]
        win.bind("<Destroy>",lambda e: self.root.after_cancel(timer[0]) if e.widget == win else None,add="+")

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
                if app.api is not None or app.resources.get_children() or (Path(tmp) / "demo").exists():
                    raise RuntimeError("未接続で起動できません")
                app.connect_demo()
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
