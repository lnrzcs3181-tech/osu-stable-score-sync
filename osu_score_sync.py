# -*- coding: utf-8 -*-
"""osu!stable 本地成绩同步工具 —— 图形界面（tkinter，零第三方依赖）。

四个 Tab：
    导出     选 osu! 目录 -> 预览成绩 -> 打包成 zip
    导入     选成绩包 -> 预演 -> 执行融合
    缺失谱面 列出本机没有的谱面：曲名 / 难度 / 官网下载链接
    备份     查看/还原/删除备份

所有耗时操作都在后台线程里跑，主线程只负责刷界面。
线程与界面之间只通过 queue.Queue 通信，绝不跨线程直接碰控件。

v2 相对 v1 的界面变化：
    * 所有错误弹窗改为「可复制」：错误文本放在 Text 控件里，可以选中、
      Ctrl+C 复制，也可以点「复制全部」一键进剪贴板，或「保存到文件」；
    * 每次启动在 logs/ 下写一份运行日志，读取出错时完整错误文本
      也会写进日志，「复制日志」按钮可以把整份日志复制出去；
    * 顶部徽章显示 scores.db 版本号，方便排查版本差异问题。
"""

from __future__ import annotations

import atexit
import os
import queue
import sys
import threading
import time
import tkinter as tk
import traceback
from tkinter import filedialog, messagebox, ttk

from export_view import ExportView
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    import core as core
    import merge as merge

APP_TITLE = "osu!stable 本地成绩同步工具 v5"
VERSION_TEXT = "v5"
CONFLICT_LABELS = ("保留目标机已有成绩（推荐）", "用成绩包里的覆盖目标", "冲突只报告，不写入")


# --------------------------------------------------------------------------- #
# 可复制的错误对话框
# --------------------------------------------------------------------------- #
class CopyableDialog(tk.Toplevel):
    """一个内容可选中、可复制的多行对话框。

    v1 用 messagebox 弹错误，文本选不中、复制不了，用户只能手抄。
    所有错误/报告都走这里。
    """

    def __init__(self, parent: tk.Misc, title: str, text: str,
                 icon: str = "error", buttons: bool = True) -> None:
        super().__init__(parent)
        self.withdraw()
        self.title(title)
        self.transient(parent.winfo_toplevel())
        self.resizable(True, True)

        icon_label = {"error": "✘", "warning": "⚠", "info": "✔"}.get(icon, "")
        color = {"error": "#a00", "warning": "#a60", "info": "#060"}.get(icon, "#333")
        head = ttk.Frame(self, padding=(12, 10, 12, 4))
        head.pack(fill="x")
        ttk.Label(head, text=icon_label, foreground=color,
                  font=("Segoe UI", 14, "bold")).pack(side="left", padx=(0, 8))
        ttk.Label(head, text=title, font=("Segoe UI", 10, "bold")).pack(side="left")

        body = ttk.Frame(self, padding=(12, 4, 12, 4))
        body.pack(fill="both", expand=True)
        self.text = tk.Text(
            body, wrap="word", font=("Consolas", 9), height=14, width=100,
            undo=False,
        )
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        self.text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")
        self.text.insert("1.0", text)
        # 只读但可选择：拿到焦点时临时解禁，失焦恢复
        self.text.bind("<FocusIn>", lambda _e: self.text.configure(state="normal"))
        self.text.bind("<FocusOut>", lambda _e: self.text.configure(state="disabled"))
        self.text.bind("<Key>", self._on_key)
        self.text.configure(state="disabled")

        if buttons:
            foot = ttk.Frame(self, padding=(12, 4, 12, 10))
            foot.pack(fill="x")
            ttk.Button(foot, text="复制全部", command=self._copy_all).pack(side="left")
            ttk.Button(foot, text="保存为文本文件…", command=self._save_as).pack(
                side="left", padx=(8, 0))
            ttk.Button(foot, text="关闭", command=self.destroy).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.deiconify()
        self.lift()
        self.focus_force()

    # 只读 Text 里仍然允许 Ctrl+A / Ctrl+C
    def _on_key(self, event) -> Optional[str]:
        if event.state & 0x4:  # Control
            key = event.keysym.lower()
            if key == "a":
                self.text.tag_add("sel", "1.0", "end")
                return "break"
            if key == "c":
                self.clipboard_clear()
                try:
                    self.clipboard_append(self.text.get("sel.first", "sel.last"))
                except tk.TclError:
                    self.clipboard_append(self.text.get("1.0", "end"))
                return "break"
        return None

    def _copy_all(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.text.get("1.0", "end-1c"))
        # 顺带把窗口标题改成已复制的确认，不打断用户
        self.title("已复制到剪贴板 - " + self.title().replace("已复制到剪贴板 - ", ""))

    def _save_as(self) -> None:
        chosen = filedialog.asksaveasfilename(
            title="把这段文字保存到…",
            defaultextension=".txt",
            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        contents = self.text.get("1.0", "end-1c")
        def work():
            with open(chosen, "w", encoding="utf-8") as handle:
                handle.write(contents)
        runner = self.master.winfo_toplevel().task_runner
        runner.background(work, lambda _: messagebox.showinfo(APP_TITLE, "已保存：%s" % chosen),
                          lambda exc, _: messagebox.showerror(APP_TITLE, "保存失败：%s" % exc))


def show_text(parent: tk.Misc, title: str, text: str, icon: str = "error") -> None:
    """对外入口：弹一个可复制对话框，并把内容同时写进日志文件。"""
    if text and icon in ("error", "warning"):
        write_error_log(text)
    CopyableDialog(parent, title, text, icon=icon)


def show_error(parent: tk.Misc, title: str, text: str) -> None:
    show_text(parent, title, text, icon="error")


def show_warning(parent: tk.Misc, title: str, text: str) -> None:
    show_text(parent, title, text, icon="warning")


# --------------------------------------------------------------------------- #
# 运行日志（可复制）
# --------------------------------------------------------------------------- #
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")


_log_queue = queue.Queue()
atexit.register(_log_queue.join)
_log_thread = None
_log_lock = threading.Lock()


def _queue_log(directory, line):
    global _log_thread
    with _log_lock:
        if _log_thread is None:
            def write_logs():
                while True:
                    item = _log_queue.get()
                    try:
                        _append_log(*item)
                    finally:
                        _log_queue.task_done()
            _log_thread = threading.Thread(target=write_logs, name="osu-log", daemon=True)
            _log_thread.start()
    _log_queue.put((directory, line))


def _append_log(directory, line):
    path = os.path.join(directory, "sync-log-%s.log" % time.strftime("%Y%m%d"))
    try:
        os.makedirs(directory, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


def write_error_log(text: str) -> None:
    """递交给单独的日志线程，慢磁盘不会阻塞界面。"""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    _queue_log(LOG_DIR, "[%s] %s\n%s\n\n" % (stamp, "-" * 60, text))


# --------------------------------------------------------------------------- #
# 后台任务框架
# --------------------------------------------------------------------------- #
class TaskRunner:
    """把函数丢到后台线程跑，结果/进度/异常通过队列回到界面。"""

    def __init__(self, root: tk.Misc) -> None:
        self.root = root
        self.queue: "queue.Queue[tuple]" = queue.Queue()
        self.thread: Optional[threading.Thread] = None
        self.active = False
        self._last_report = 0.0
        self.pump_id = None
        self.cancelled = threading.Event()
        self._pump()

    # ---- 对外 ---- #
    @property
    def busy(self) -> bool:
        return self.active

    def start(self, func, on_done=None, on_error=None, on_progress=None,
              on_cancel=None) -> bool:
        if self.busy:
            show_warning(self.root, APP_TITLE, "还有任务在跑，请等它结束。")
            return False
        self.active = True
        self._last_report = 0.0
        self.cancelled.clear()
        self.thread = threading.Thread(
            target=self._run,
            args=(func, on_done, on_error, on_progress, on_cancel),
            daemon=True,
        )
        self.thread.start()
        return True

    def background(self, work, done, failed=None):
        """独立的只读/显示任务，可与前台导出或导入同时运行。"""
        def run():
            try:
                result = work()
            except Exception as exc:
                if failed:
                    self.queue.put(("callback", failed, (exc, traceback.format_exc())))
                else:
                    write_error_log(traceback.format_exc())
            else:
                self.queue.put(("callback", done, (result,)))
        threading.Thread(target=run, daemon=True).start()

    def cancel(self) -> None:
        self.cancelled.set()

    # ---- 内部 ---- #
    def _report(self, done, total, note) -> None:
        now = time.monotonic()
        if now - self._last_report >= 0.075 or done == total:
            self._last_report = now
            self.queue.put(("progress", done, total, note))

    def _run(self, func, on_done, on_error, on_progress, on_cancel) -> None:
        try:
            result = func(self)
            self.queue.put(("done", result, on_done))
        except InterruptedError:
            self.queue.put(("cancelled", on_cancel))
        except Exception as exc:  # noqa: BLE001
            self.queue.put(("error", exc, traceback.format_exc(), on_error))

    def _pump(self) -> None:
        try:
            deadline = time.monotonic() + 0.012
            while time.monotonic() < deadline:
                message = self.queue.get_nowait()
                kind = message[0]
                if kind == "callback":
                    _kind, callback, args = message
                    callback(*args)
                elif kind == "progress":
                    _done, total, note = message[1], message[2], message[3]
                    self._progress_hook(_done, total, note)
                elif kind == "done":
                    self.active = False
                    _k, result, callback = message
                    self._progress_hook(-1, -1, "")
                    if callback is not None:
                        callback(result)
                elif kind == "cancelled":
                    self.active = False
                    _k, callback = message
                    self._progress_hook(-1, -1, "")
                    if callback is not None:
                        callback()
                elif kind == "error":
                    self.active = False
                    _k, exc, detail, callback = message
                    self._progress_hook(-1, -1, "")
                    if callback is not None:
                        callback(exc, detail)
                    else:
                        show_error(self.root, "任务出错", "%s\n\n%s" % (exc, detail))
        except queue.Empty:
            pass
        except Exception:  # noqa: BLE001  单个回调出错不能让轮询停摆
            write_error_log(traceback.format_exc())
        finally:
            self.pump_id = self.root.after(15 if self.queue.empty() else 1, self._pump)

    # 由主窗口挂接
    def _progress_hook(self, done, total, note) -> None:
        hook = getattr(self.root, "on_task_progress", None)
        if callable(hook):
            hook(done, total, note)


# --------------------------------------------------------------------------- #
# 主窗口
# --------------------------------------------------------------------------- #
class SyncApp:
    def __init__(self, root: tk.Tk, cache_dir=None) -> None:
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1080x720")
        self.root.minsize(940, 620)

        self.runner = TaskRunner(root)
        root.task_runner = self.runner
        root.on_task_progress = self._on_progress

        # 状态
        self.folder = tk.StringVar(value="")
        self.folder_info: Optional[core.OsuFolderInfo] = None
        self.db = None
        self.beatmaps = None
        self.cache_dir = cache_dir if cache_dir is not None else os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "cache")
        self.view = ExportView()
        self._page_rows = {}
        self._search_after = None
        self._log_after = None
        self._folder_after = None
        self._filter_generation = 0
        self._folder_generation = 0
        self._backup_generation = 0
        self._scan_cancel = None
        self._missing_generation = 0
        self._plan_generation = 0
        self._filter_pending = False
        self._missing_plan = None
        self.missing_items = []
        self._ui_ready = threading.Event()

        self.pack_path = tk.StringVar(value="")
        self.loaded_pack = None
        self.current_plan: Optional[merge.MergePlan] = None

        self.include_replays = tk.BooleanVar(value=True)    # v5：默认包含回放
        self.v1_compat = tk.BooleanVar(value=True)          # 导出包兼容旧版 v1 工具
        self.filter_players = tk.BooleanVar(value=False)    # 用户要求：默认不过滤

        self._restore_folder()
        self._build_ui()
        self.log("启动 %s（Python %s）" % (VERSION_TEXT, sys.version.split()[0]))
        self.root.after_idle(self._ui_ready.set)

    # ------------------------------------------------------------------ #
    # 界面搭建
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        self._build_top()
        self._build_tabs()
        self._build_bottom()

    def _build_top(self) -> None:
        frame = ttk.LabelFrame(self.root, text="osu! 文件夹", padding=(10, 8))
        frame.pack(fill="x", padx=10, pady=(10, 6))

        row = ttk.Frame(frame)
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.folder).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="浏览…", width=9, command=self._pick_folder).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="读取", width=7, command=self._load_folder).pack(side="left", padx=(6, 0))

        info = ttk.Frame(frame)
        info.pack(fill="x", pady=(8, 0))
        self.folder_badge = ttk.Label(info, text="尚未选择 osu! 文件夹", foreground="#666")
        self.folder_badge.pack(side="left")

        right = ttk.Frame(info)
        right.pack(side="right")
        # 读取失败时的快捷入口：错误详情 + 诊断
        ttk.Button(right, text="错误详情", width=8, command=self._show_folder_error_detail).pack(side="left")
        self.diag_button = ttk.Button(right, text="运行诊断", width=8,
                                      command=self._run_diag)
        self.diag_button.pack(side="left", padx=(6, 0))
        self.diag_button.pack_forget()   # 只有出错时才显示

        self.process_label = ttk.Label(info, text="", foreground="#666")
        self.process_label.pack(side="right", padx=(0, 8))

    def _build_tabs(self) -> None:
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=4)
        self.tab_export = ttk.Frame(self.notebook, padding=8)
        self.tab_import = ttk.Frame(self.notebook, padding=8)
        self.tab_missing = ttk.Frame(self.notebook, padding=8)
        self.tab_backup = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(self.tab_export, text="  导出（打包）  ")
        self.notebook.add(self.tab_import, text="  导入（融合）  ")
        self.notebook.add(self.tab_missing, text="  缺失谱面  ")
        self.notebook.add(self.tab_backup, text="  备份与回滚  ")
        self._build_export_tab()
        self._tab_builders = {str(self.tab_import): self._build_import_tab,
                              str(self.tab_missing): self._build_missing_tab,
                              str(self.tab_backup): self._build_backup_tab}
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

    def _ensure_tab(self, tab):
        build = self._tab_builders.pop(str(tab), None)
        if build:
            build()
        return build is not None

    def _on_tab_changed(self, _event=None):
        tab = self.notebook.select()
        if self._ensure_tab(tab) and tab == str(self.tab_backup):
            self._refresh_backups()

    # ---------------- 导出 Tab ---------------- #
    def _build_export_tab(self) -> None:
        options = ttk.LabelFrame(self.tab_export, text="导出选项", padding=(10, 8))
        options.pack(fill="x")

        row1 = ttk.Frame(options)
        row1.pack(fill="x")
        ttk.Label(row1, text="范围：").pack(side="left")
        self.scope_var = tk.StringVar(value="all")
        ttk.Radiobutton(row1, text="全部", variable=self.scope_var, value="all",
                        command=self._refresh_export_table).pack(side="left")
        ttk.Radiobutton(row1, text="最近 30 天", variable=self.scope_var, value="days30",
                        command=self._refresh_export_table).pack(side="left", padx=(8, 0))
        ttk.Radiobutton(row1, text="最近 7 天", variable=self.scope_var, value="days7",
                        command=self._refresh_export_table).pack(side="left", padx=(8, 0))

        ttk.Label(row1, text="搜索谱面名 / 玩家名").pack(side="left", padx=(18, 4))
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(row1, textvariable=self.search_var, width=26)
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.search_var.trace_add("write", self._schedule_search)

        row2 = ttk.Frame(options)
        row2.pack(fill="x", pady=(8, 0))
        ttk.Checkbutton(row2, text="包含回放文件（体积约 10 MB；不勾选则只有排行榜成绩，约 150 KB）",
                        variable=self.include_replays).pack(side="left")

        row2b = ttk.Frame(options)
        row2b.pack(fill="x", pady=(8, 0))
        ttk.Checkbutton(
            row2b,
            text="v1 兼容模式（推荐勾选：导出的成绩包旧版 v1 工具也能读取；osu! 两种编码都认）",
            variable=self.v1_compat,
        ).pack(side="left")

        row3 = ttk.Frame(options)
        row3.pack(fill="x", pady=(8, 0))
        self.select_filtered_button = ttk.Button(row3, text="全选", width=8,
                                                  command=lambda: self._select_all_export(True))
        self.select_filtered_button.pack(side="left")
        self.deselect_filtered_button = ttk.Button(row3, text="全不选", width=9,
                                                    command=lambda: self._select_all_export(False))
        self.deselect_filtered_button.pack(side="left", padx=(6, 0))
        ttk.Button(row3, text="清空全部选择",
                   command=self._clear_export_selection).pack(side="left", padx=(6, 0))
        self.export_count_label = ttk.Label(row3, text="已选 0 条（当前筛选 0 条 / 共 0 条）")
        self.export_count_label.pack(side="left", padx=(12, 0))
        ttk.Button(row3, text="生成成绩包…", command=self._do_export).pack(side="right")

        pages = ttk.Frame(self.tab_export)
        pages.pack(side="bottom", fill="x", pady=(6, 0))
        self.prev_button = ttk.Button(pages, text="上一页", state="disabled",
                                      command=lambda: self._change_page(-1))
        self.prev_button.pack(side="left")
        self.page_label = ttk.Label(pages, text="第 1 / 1 页　共 0 条")
        self.page_label.pack(side="left", padx=10)
        self.next_button = ttk.Button(pages, text="下一页", state="disabled",
                                      command=lambda: self._change_page(1))
        self.next_button.pack(side="left")

        columns = ("selected", "beatmap", "score", "acc", "mods", "time", "replay")
        self.export_tree = ttk.Treeview(self.tab_export, columns=columns, show="headings",
                                        height=16, selectmode="none")
        headings = {
            "selected": ("选", 42),
            "beatmap": ("谱面", 360),
            "score": ("分数", 96),
            "acc": ("准确率", 76),
            "mods": ("Mod", 88),
            "time": ("游玩时间", 148),
            "replay": ("回放", 52),
        }
        for key, (text, width) in headings.items():
            self.export_tree.heading(key, text=text)
            anchor = "w" if key == "beatmap" else "center"
            self.export_tree.column(key, width=width, anchor=anchor,
                                    stretch=(key == "beatmap"))
        scroll = ttk.Scrollbar(self.tab_export, orient="vertical",
                               command=self.export_tree.yview)
        self.export_tree.configure(yscrollcommand=scroll.set)
        self.export_tree.pack(side="left", fill="both", expand=True, pady=(8, 0))
        scroll.pack(side="left", fill="y", pady=(8, 0))
        self.export_tree.bind("<Button-1>", self._on_export_click)
        self.export_tree.tag_configure("missing", foreground="#b8860b")


    # ---------------- 导入 Tab ---------------- #
    def _build_import_tab(self) -> None:
        source = ttk.LabelFrame(self.tab_import, text="成绩包", padding=(10, 8))
        source.pack(fill="x")

        row = ttk.Frame(source)
        row.pack(fill="x")
        path_entry = ttk.Entry(row, textvariable=self.pack_path)
        path_entry.pack(side="left", fill="x", expand=True)
        path_entry.bind("<Return>", lambda _event: self._load_pack())
        self.pack_path.trace_add("write", self._on_pack_path_changed)
        ttk.Button(row, text="选择文件…", width=11,
                   command=self._pick_pack).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="选择文件夹…", width=12,
                   command=self._pick_pack_folder).pack(side="left", padx=(6, 0))

        self.pack_badge = ttk.Label(source, text="尚未选择成绩包", foreground="#666")
        self.pack_badge.pack(fill="x", pady=(8, 0))

        opts = ttk.LabelFrame(self.tab_import, text="融合选项", padding=(10, 8))
        opts.pack(fill="x", pady=(8, 0))

        row2 = ttk.Frame(opts)
        row2.pack(fill="x")
        ttk.Label(row2, text="冲突处理：").pack(side="left")
        combo = ttk.Combobox(row2, state="readonly", width=30,
                             values=CONFLICT_LABELS)
        combo.current(0)
        combo.pack(side="left")
        combo.bind("<<ComboboxSelected>>", self._on_conflict_change)
        self.conflict_combo = combo

        row3 = ttk.Frame(opts)
        row3.pack(fill="x", pady=(8, 0))
        self.filter_check = ttk.Checkbutton(
            row3, text="只导入与目标机相同玩家名的成绩", variable=self.filter_players,
            command=self._invalidate_plan,
        )
        self.filter_check.pack(side="left")
        self.filter_hint = ttk.Label(row3, text="", foreground="#666")
        self.filter_hint.pack(side="left", padx=(10, 0))

        actions = ttk.Frame(self.tab_import)
        actions.pack(fill="x", pady=(8, 0))
        ttk.Button(actions, text="预演（不写盘）", command=self._do_preview).pack(side="left")
        self.import_button = ttk.Button(actions, text="执行融合", command=self._do_import,
                                        state="disabled")
        self.import_button.pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="查看报告", command=self._show_report).pack(side="right")

        self.report_text = tk.Text(self.tab_import, height=15, wrap="word",
                                   font=("Consolas", 9))
        report_scroll = ttk.Scrollbar(self.tab_import, orient="vertical",
                                      command=self.report_text.yview)
        self.report_text.configure(yscrollcommand=report_scroll.set)
        self.report_text.pack(side="left", fill="both", expand=True, pady=(8, 0))
        report_scroll.pack(side="left", fill="y", pady=(8, 0))
        self.report_text.insert("1.0", "预演后这里会显示详细结果。\n")
        self.report_text.configure(state="disabled")

    # ---------------- 缺失谱面 Tab（v3 新增） ---------------- #
    def _build_missing_tab(self) -> None:
        hint = ttk.Label(
            self.tab_missing,
            text="这里列出「本机没有、但成绩包里有人打过」的谱面。"
                 "双击某行可直接打开 osu! 官网下载页；也可复制链接或导出 CSV。",
            foreground="#555",
        )
        hint.pack(fill="x")

        bar = ttk.Frame(self.tab_missing)
        bar.pack(fill="x", pady=(8, 0))
        self.lookup_button = ttk.Button(
            bar, text="联网查询缺失谱面", command=self._do_lookup_missing
        )
        self.lookup_button.pack(side="left")
        ttk.Button(bar, text="打开选中", command=self._open_selected_missing).pack(
            side="left", padx=(8, 0)
        )
        ttk.Button(bar, text="复制全部链接", command=self._copy_missing_links).pack(
            side="left", padx=(8, 0)
        )
        ttk.Button(bar, text="复制清单", command=self._copy_missing_text).pack(
            side="left", padx=(8, 0)
        )
        ttk.Button(bar, text="导出 CSV…", command=self._save_missing_csv).pack(
            side="left", padx=(8, 0)
        )
        self.missing_count_label = ttk.Label(bar, text="暂无数据（先到「导入」页点预演）",
                                             foreground="#666")
        self.missing_count_label.pack(side="right")

        columns = ("index", "title", "diff", "mode", "scores", "setid", "source", "url")
        self.missing_tree = ttk.Treeview(self.tab_missing, columns=columns,
                                         show="headings", height=18)
        for key, (text, width, anchor) in {
            "index": ("#", 44, "center"),
            "title": ("曲名", 300, "w"),
            "diff": ("难度", 190, "w"),
            "mode": ("模式", 68, "center"),
            "scores": ("影响成绩", 76, "center"),
            "setid": ("谱面集 ID", 92, "center"),
            "source": ("信息来源", 76, "center"),
            "url": ("官网链接", 300, "w"),
        }.items():
            self.missing_tree.heading(key, text=text)
            self.missing_tree.column(key, width=width, anchor=anchor,
                                     stretch=(key in ("title", "url")))
        scroll = ttk.Scrollbar(self.tab_missing, orient="vertical",
                               command=self.missing_tree.yview)
        self.missing_tree.configure(yscrollcommand=scroll.set)
        self.missing_tree.pack(side="left", fill="both", expand=True, pady=(8, 0))
        scroll.pack(side="left", fill="y", pady=(8, 0))
        self.missing_tree.bind("<Double-1>", lambda _e: self._open_selected_missing())
        self.missing_tree.tag_configure("unknown", foreground="#a00")
        self.missing_tree.tag_configure("noset", foreground="#b8860b")

    # ---------------- 备份 Tab ---------------- #
    def _build_backup_tab(self) -> None:
        bar = ttk.Frame(self.tab_backup)
        bar.pack(fill="x")
        ttk.Button(bar, text="刷新列表", command=self._refresh_backups).pack(side="left")
        ttk.Button(bar, text="还原选中备份", command=self._do_restore).pack(side="left", padx=(8, 0))
        ttk.Button(bar, text="删除选中备份", command=self._do_delete_backup).pack(
            side="left", padx=(8, 0))
        ttk.Button(bar, text="打开备份目录", command=self._open_backup_dir).pack(side="left", padx=(8, 0))

        columns = ("time", "size", "md5", "file")
        self.backup_tree = ttk.Treeview(self.tab_backup, columns=columns, show="headings",
                                        height=18)
        for key, (text, width) in {
            "time": ("备份时间", 168),
            "size": ("大小", 88),
            "md5": ("md5（前 12 位）", 130),
            "file": ("文件名", 420),
        }.items():
            self.backup_tree.heading(key, text=text)
            self.backup_tree.column(key, width=width,
                                    anchor="w" if key == "file" else "center")
        scroll = ttk.Scrollbar(self.tab_backup, orient="vertical",
                               command=self.backup_tree.yview)
        self.backup_tree.configure(yscrollcommand=scroll.set)
        self.backup_tree.pack(side="left", fill="both", expand=True, pady=(8, 0))
        scroll.pack(side="left", fill="y", pady=(8, 0))

    # ---------------- 底部 ---------------- #
    def _build_bottom(self) -> None:
        bottom = ttk.Frame(self.root, padding=(10, 0, 10, 8))
        bottom.pack(fill="x")

        self.progress = ttk.Progressbar(bottom, mode="determinate")
        self.progress.pack(fill="x", side="top")

        row = ttk.Frame(bottom)
        row.pack(fill="x", pady=(4, 0))
        self.status = ttk.Label(row, text="就绪", foreground="#333")
        self.status.pack(side="left")
        self.cancel_button = ttk.Button(row, text="取消任务", state="disabled",
                                        command=self._cancel_task)
        self.cancel_button.pack(side="right")
        ttk.Button(row, text="复制日志", command=self._copy_log).pack(side="right", padx=(0, 8))
        ttk.Button(row, text="打开日志文件", command=self._open_log_file).pack(side="right", padx=(0, 8))

        log_frame = ttk.LabelFrame(self.root, text="日志（可选中复制，同时写入 logs/）", padding=(6, 4))
        log_frame.pack(fill="x", padx=10, pady=(0, 10))
        self.log_text = tk.Text(log_frame, height=5, wrap="word", font=("Consolas", 9))
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="left", fill="y")

    # ------------------------------------------------------------------ #
    # 通用工具
    # ------------------------------------------------------------------ #
    def log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log_text.insert("end", "[%s] %s\n" % (stamp, message))
        if self._log_after is None:
            def scroll():
                self._log_after = None
                self.log_text.see("end")
            self._log_after = self.root.after(1, scroll)
        _queue_log(LOG_DIR, "[%s] %s\n" % (stamp, message))

    def _copy_log(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(self.log_text.get("1.0", "end-1c"))
        self.set_status("日志已复制到剪贴板", "#060")

    def _open_log_file(self) -> None:
        path = os.path.join(LOG_DIR, "sync-log-%s.log" % time.strftime("%Y%m%d"))
        def done(found):
            if found:
                self._open_in_explorer(path)
            else:
                messagebox.showinfo(APP_TITLE, "今天的日志文件还没有内容。")
        self.runner.background(lambda: os.path.isfile(path), done)

    def set_status(self, text: str, color: str = "#333") -> None:
        self.status.configure(text=text, foreground=color)

    def _on_progress(self, done: int, total: int, note: str) -> None:
        if done < 0:
            self.progress.configure(mode="determinate", value=0, maximum=100)
            self.cancel_button.configure(state="disabled")
            return
        self.cancel_button.configure(state="normal")
        if total <= 0:
            self.progress.configure(mode="indeterminate")
            return
        self.progress.configure(mode="determinate", maximum=total, value=done)
        self.set_status("%d / %d  %s" % (done, total, note))

    def _cancel_task(self) -> None:
        if self.runner.busy:
            self.runner.cancel()
        elif self._scan_cancel is not None:
            self._scan_cancel.set()
        self.set_status("正在取消…", "#a00")

    def _set_busy(self, busy: bool, text: str = "") -> None:
        if busy:
            self.set_status(text or "处理中…", "#005")
        self.cancel_button.configure(state="normal" if busy else "disabled")

    def _require_folder(self) -> bool:
        if self.folder_info and self.folder_info.ok and self.folder_info.folder != self.folder.get().strip():
            show_warning(self.root, APP_TITLE, "目录已更改，请先点「读取」。")
            return False
        if self.folder_info is None or not self.folder_info.ok or self.db is None:
            message = self._folder_error_text() or "请先选择一个有效的 osu! 文件夹并点「读取」。"
            if self.folder_info is not None and not self.folder_info.ok:
                show_error(self.root, "读取 osu! 文件夹失败", message)
            else:
                show_warning(self.root, APP_TITLE, message)
            return False
        return True

    def _folder_error_text(self) -> str:
        if self.folder_info is not None and self.folder_info.error:
            return "目录：%s\n\n%s" % (self.folder_info.folder, self.folder_info.error)
        return ""

    # ------------------------------------------------------------------ #
    # 文件夹
    # ------------------------------------------------------------------ #
    def _pick_folder(self) -> None:
        chosen = filedialog.askdirectory(title="选择 osu!stable 安装目录（含 scores.db）")
        if chosen:
            self.folder.set(os.path.normpath(chosen))
            self._load_folder()

    def _restore_folder(self) -> None:
        settings = self._cache_file("settings.json")
        parsed = self._cache_file("scores_db.pkl")
        generation = self._folder_generation

        def show_loading(folder):
            if generation == self._folder_generation and not self.folder.get().strip():
                self.folder.set(folder)
                self.folder_badge.configure(text="读取中…", foreground="#666")
                self.set_status("正在读取 scores.db …", "#005")

        def work():
            import core as core
            import safety as safety
            folder = core.load_osu_path(settings)
            if not folder:
                return folder, None, None
            try:
                size = os.path.getsize(safety.scores_db_path(folder))
            except OSError:
                return folder, None, None
            self.runner.queue.put(("callback", show_loading, (folder,)))
            # 小库与 Tk 布局同时读取，大库的纯 Python 解析让首次布局先运行。
            if size > 2 * 1024 * 1024:
                self._ui_ready.wait()
            if generation != self._folder_generation:
                return folder, None, None
            info = core.inspect_osu_folder(folder, cache_path=parsed, defer_cache_write=True)
            view = ExportView(info.db.all_scores() if info.ok else ())
            return folder, info, view

        def done(result):
            folder, info, view = result
            if generation != self._folder_generation or self.folder.get().strip() not in ("", folder):
                return
            if info is not None and info.ok:
                self.folder.set(folder)
                self._on_folder_loaded(info, view)
            elif folder:
                self.folder.set("")
                self.folder_badge.configure(text="尚未选择 osu! 文件夹", foreground="#666")
                self.set_status("上次使用的目录已失效，请重新选择", "#a60")

        self.runner.background(work, done)

    def _load_folder(self) -> None:
        folder = self.folder.get().strip()
        if not folder:
            return
        if self.runner.busy:
            show_warning(self.root, APP_TITLE, "请等当前任务结束后再读取目录。")
            return

        folder = os.path.abspath(folder)
        self.folder.set(folder)
        self._folder_generation += 1
        if self._folder_after is not None:
            self.root.after_cancel(self._folder_after)
            self._folder_after = None
        self._filter_generation += 1
        if self._scan_cancel is not None:
            self._scan_cancel.set()
            self._scan_cancel = None
        if self.folder_info is None or self.folder_info.folder != folder:
            self.beatmaps = None
        self._invalidate_plan()
        self.folder_info = None
        self.db = None
        self.process_label.configure(text="")
        self.set_status("正在读取 scores.db …", "#005")
        self.folder_badge.configure(text="读取中…", foreground="#666")
        cache_path = self._cache_file("scores_db.pkl")
        settings = self._cache_file("settings.json")

        def work(runner):
            import core as core
            info = core.inspect_osu_folder(folder, cache_path=cache_path, defer_cache_write=True)
            if runner.cancelled.is_set():
                raise InterruptedError
            if info.ok:
                core.save_osu_path(settings, folder)
            view = ExportView(info.db.all_scores() if info.ok else ())
            return info, view

        def done(result):
            info, view = result
            if folder != self.folder.get().strip():
                self.folder_badge.configure(text="目录已更改，请点「读取」", foreground="#666")
                return
            self._on_folder_loaded(info, view)

        self.runner.start(work, on_done=done, on_error=self._on_folder_error,
                          on_cancel=lambda: self.set_status("已取消读取", "#a60"))

    def _on_folder_loaded(self, info, view) -> None:
        self.folder_info = info
        view.selected = self.view.selected
        self.view = view
        self.db = info.db
        if not info.ok:
            self._render_export_page()
            self.folder_badge.configure(text="✘ " + (info.error_head or "读取失败"),
                                        foreground="#a00")
            self.diag_button.pack()
            self.set_status("读取失败（点「错误详情」查看完整信息，可复制）", "#a00")
            self.log("读取失败：\n" + info.error)
            write_error_log("读取 osu! 文件夹失败\n目录：%s\n%s" % (info.folder, info.error))
            return

        self.diag_button.pack_forget()
        badge = info.badge_text
        self.folder_badge.configure(text="✔ " + badge, foreground="#060")
        self.process_label.configure(text="正在检查游戏进程…", foreground="#666")
        self.set_status("已读取 scores.db", "#060")
        self.log("已加载：%s" % badge)
        self._refresh_export_table()

        generation = self._folder_generation
        def process_checked(state):
            if self.folder_info and self._folder_generation == generation:
                self.folder_info.process_state = state
                self.process_label.configure(text=self.folder_info.process_text,
                                             foreground="#a00" if state == "running" else "#666")
        def check_process():
            from safety import check_osu_running
            return check_osu_running()
        def start_cache():
            if info.pending_cache_key is not None:
                from core import save_parsed_cache

                # 非守护线程允许首屏先交互，并在用户随即关闭窗口时写完整缓存。
                threading.Thread(
                    target=save_parsed_cache,
                    args=(self._cache_file("scores_db.pkl"), info.pending_cache_key, info.db),
                    name="osu-score-cache", daemon=False,
                ).start()
                info.pending_cache_key = None

        def start_process():
            self.runner.background(check_process, process_checked)

        jobs = [start_process]
        if hasattr(self, "backup_tree"):
            jobs.append(self._refresh_backups)
        jobs.extend((self._load_beatmaps_async, start_cache))

        def run_next():
            self._folder_after = None
            if generation != self._folder_generation:
                return
            # 普通窗口须先映射，隐藏的自测窗按同样的空闲绘制顺序推进。
            if not self.root.winfo_ismapped() and self.root.state() == "normal":
                self._folder_after = self.root.after(10, run_next)
                return
            jobs.pop(0)()
            if jobs:
                self._folder_after = self.root.after(1, run_next)

        def after_paint():
            self._folder_after = None
            if generation == self._folder_generation:
                # 绘制也在 idle 队列中；让这轮 idle 完整返回后再启动后台工作。
                self._folder_after = self.root.after(1, run_next)

        self._folder_after = self.root.after_idle(after_paint)

    def _show_folder_error_detail(self) -> None:
        text = self._folder_error_text()
        if not text:
            messagebox.showinfo(APP_TITLE, "当前没有读取错误。")
            return
        show_error(self.root, "读取 osu! 文件夹失败", text)

    def _run_diag(self) -> None:
        """对当前目录跑只读诊断，结果弹在可复制对话框里。"""
        folder = self.folder.get().strip()
        if not folder:
            messagebox.showinfo(APP_TITLE, "请先选择 osu! 目录。")
            return

        def work(runner):
            import diag as diag
            return diag.analyze(folder)

        def done(report: str) -> None:
            self.log("诊断完成")
            show_text(self.root, "scores.db 诊断结果（只读）", report, icon="info")

        def failed(exc, detail) -> None:
            show_error(self.root, "诊断失败", "%s\n\n%s" % (exc, detail))

        self._set_busy(True, "正在诊断…")
        self.runner.start(work, on_done=done, on_error=failed)

    def _on_folder_error(self, exc, detail) -> None:
        self._invalidate_plan()
        self.folder_badge.configure(text="✘ 读取异常", foreground="#a00")
        self.set_status("读取异常", "#a00")
        self.log("读取异常：%s" % exc)
        show_error(self.root, "读取 osu! 文件夹异常", "读取 osu! 文件夹失败：\n%s\n\n%s" % (exc, detail))

    def _load_beatmaps_async(self) -> None:
        folder = self.folder_info.folder
        cache_path = self._cache_file("beatmap_md5.json")
        cancel = threading.Event()
        self._scan_cancel = cancel

        def work():
            import core as core
            last_update = 0.0

            def progress(done, total, note):
                nonlocal last_update
                now = time.monotonic()
                if now - last_update >= 0.1:
                    last_update = now
                    self.runner.queue.put(("callback", update, (done, total, note)))

            return core.build_beatmap_index(folder, cache_path, progress=progress,
                                            should_cancel=cancel.is_set)

        def update(done, total, note):
            if self._scan_cancel is cancel and not self.runner.busy:
                self._on_progress(done, total, "扫描谱面 " + note)

        def done(index):
            if self._scan_cancel is cancel:
                self._scan_cancel = None
                if cancel.is_set():
                    self._on_beatmaps_cancelled()
                else:
                    self._on_beatmaps_loaded(index)

        def failed(exc, detail):
            if self._scan_cancel is not cancel:
                return
            self._scan_cancel = None
            if isinstance(exc, InterruptedError):
                self._on_beatmaps_cancelled()
            else:
                if not self.runner.busy:
                    self._on_progress(-1, -1, "")
                    self.set_status("扫描谱面失败；成绩仍可导出", "#a60")
                self.log("扫描谱面失败：%s" % exc)

        self._set_busy(True, "正在扫描谱面，成绩已可操作…")
        self.runner.background(work, done, failed)

    def _on_beatmaps_loaded(self, index) -> None:
        self.beatmaps = index
        updates = []
        for iid, score in self._page_rows.items():
            name, tags = self._beatmap_cells(score)
            updates.append((iid, name, tags))
        self._update_tree_rows(updates, """
            lassign $row iid name tags
            $tree set $iid beatmap $name
            $tree item $iid -tags $tags
        """)
        if self.search_var.get().strip() and self._search_after is None:
            self._refresh_export_table(keep_page=True)
        if not self.runner.busy:
            self._on_progress(-1, -1, "")
            self.set_status("谱面索引就绪（%d 个）" % len(index), "#060")
        self.log("谱面索引：%d 个谱面（缓存命中 %d，新算 %d）"
                 % (len(index), index.cache_hits, index.cache_misses))

    def _on_beatmaps_cancelled(self) -> None:
        if not self.runner.busy:
            self._on_progress(-1, -1, "")
            self.set_status("谱面扫描已取消", "#a60")
        self.log("谱面扫描已取消，未改动已有谱面索引。")

    # ------------------------------------------------------------------ #
    # 导出
    # ------------------------------------------------------------------ #
    def _schedule_search(self, *_args):
        self._set_filter_pending(True)
        if self._search_after is not None:
            self.root.after_cancel(self._search_after)
        self._filter_generation += 1
        self._search_after = self.root.after(250, self._refresh_export_table)

    def _refresh_export_table(self, keep_page=False) -> None:
        if self._search_after is not None:
            self.root.after_cancel(self._search_after)
            self._search_after = None
        self._filter_generation += 1
        generation = self._filter_generation
        view = self.view
        query, scope, index = self.search_var.get(), self.scope_var.get(), self.beatmaps

        def apply(matches):
            if view is self.view and generation == self._filter_generation:
                view.apply_filter(matches, keep_page)
                self._render_export_page()
                self._set_filter_pending(False)

        if scope == "all" and not query.strip():
            apply((view.scores, view.keys))
        else:
            self._set_filter_pending(True)
            self.runner.background(lambda: view.matches(scope, query, index), apply)

    def _set_filter_pending(self, pending):
        self._filter_pending = pending
        state = "disabled" if pending else "normal"
        self.select_filtered_button.configure(state=state)
        self.deselect_filtered_button.configure(state=state)

    def _change_page(self, delta) -> None:
        page = min(max(self.view.page + delta, 0), self.view.page_count - 1)
        if self.view.page != page:
            self.view.page = page
            self._render_export_page()
            self.export_tree.yview_moveto(0)

    def _beatmap_cells(self, score):
        md5 = score.beatmap_md5
        if self.beatmaps is None:
            return md5[:12] + "…", ()
        name = self.beatmaps.short_name_of(md5)
        tags = () if self.beatmaps.get(md5) else ("missing",)
        return name, tags

    def _render_export_page(self) -> None:
        rows = {}
        updates = []
        replay_names = self.folder_info.replay_names if self.folder_info else set()
        for n, score in enumerate(self.view.page_scores()):
            # Tk 行只是可复用的页面槽位；勾选与导出均使用 score.key。
            iid = "row%d" % n
            rows[iid] = score
            if self._page_rows.get(iid) is score:
                continue
            name, tags = self._beatmap_cells(score)
            values = ("☑" if score.key in self.view.selected else "☐", name,
                      "{:,}".format(score.total_score), "%.2f%%" % score.accuracy,
                      score.mods_text, score.play_time_text(),
                      "有" if score.replay_filename.lower() in replay_names else "—")
            updates.append((iid, iid in self._page_rows, values, tags))
        self._update_tree_rows(updates, """
            lassign $row iid exists values tags
            if {$exists} {
                $tree item $iid -values $values -tags $tags
            } else {
                $tree insert {} end -id $iid -values $values -tags $tags
            }
        """)
        removed = self._page_rows.keys() - rows.keys()
        if removed:
            self.export_tree.delete(*removed)
        self._page_rows = rows
        self.prev_button.configure(state="normal" if self.view.page else "disabled")
        self.next_button.configure(
            state="normal" if self.view.page + 1 < self.view.page_count else "disabled")
        self.page_label.configure(text="第 %d / %d 页　共 %d 条" % (
            self.view.page + 1, self.view.page_count, len(self.view.filtered)))
        self._update_export_count()

    def _update_tree_rows(self, rows, operation):
        """用一次 Tk 调用完成单页更新，避免与扫描线程反复争抢 GIL。

        operation 仅使用程序内固定的 Tcl 代码。谱面名、玩家名等始终作为
        列表参数传入，Tcl 不会将数据里的括号、分号或其他字符解释为代码。
        """
        if rows:
            loop = "foreach row $rows {" + operation + "}"
            self.export_tree.tk.call("apply", (("tree", "rows"), loop),
                                     self.export_tree._w, tuple(rows))

    def _update_export_count(self):
        self.export_count_label.configure(text="已选 %d 条（当前筛选 %d 条 / 共 %d 条）" % (
            self.view.selected_count, len(self.view.filtered), len(self.view.scores)))

    def _on_export_click(self, event) -> None:
        row = self.export_tree.identify_row(event.y)
        column = self.export_tree.identify_column(event.x)
        if row and column == "#1":
            self._toggle_row(row)

    def _toggle_row(self, iid: str) -> None:
        score = self._page_rows.get(iid)
        if score is None:
            return
        key = score.key
        if key in self.view.selected:
            self.view.selected.remove(key)
            mark = "☐"
        else:
            self.view.selected.add(key)
            mark = "☑"
        for row, record in self._page_rows.items():
            if record.key == key:
                self.export_tree.set(row, "selected", mark)
        self._update_export_count()

    def _sync_checkmarks(self):
        updates = [(iid, "☑" if score.key in self.view.selected else "☐")
                   for iid, score in self._page_rows.items()]
        self._update_tree_rows(updates, """
            lassign $row iid mark
            $tree set $iid selected $mark
        """)
        self._update_export_count()

    def _select_all_export(self, selected: bool) -> None:
        if self._filter_pending:
            return
        self.view.select_filtered(selected)
        self._sync_checkmarks()

    def _clear_export_selection(self) -> None:
        self.view.selected.clear()
        self._sync_checkmarks()

    def _do_export(self) -> None:
        if not self._require_folder():
            return
        if not self.view.selected:
            show_warning(self.root, APP_TITLE,
                         "还没有选中任何成绩。点每行最左边的「☐」可以勾选。")
            return

        folder = self.folder_info.folder
        cache_path = self._cache_file("scores_db.pkl")
        current = self.view
        selected = current.selected.copy()

        def work(runner):
            # 目录可能被 osu! 或其他程序改动，确认数量必须来自此刻的磁盘库。
            import core as core
            info = core.inspect_osu_folder(folder, cache_path=cache_path)
            if not info.ok:
                raise ValueError(info.error)
            latest = ExportView(info.db.all_scores())
            latest.selected = selected.copy()
            chosen, removed = latest.chosen_scores()
            if runner.cancelled.is_set():
                raise InterruptedError
            return info, latest, chosen, removed

        def checked(result):
            if current is not self.view or self.folder.get().strip() != folder:
                self.set_status("目录已更改，请重新读取后导出", "#a60")
                return
            info, latest, chosen, removed = result
            latest.selected = current.selected
            latest.selected.intersection_update(latest.keys)
            info.process_state = self.folder_info.process_state
            self.folder_info = info
            self.db = info.db
            latest.page = current.page
            self.view = latest
            self._refresh_export_table(keep_page=True)
            notice = "已剔除 %d 条不在当前成绩库中的选择" % removed if removed else ""
            if notice:
                self.log(notice)
                self.set_status(notice, "#a60")
            if not chosen:
                self.set_status(notice or "当前成绩库没有选中的成绩", "#a60")
                return
            if not messagebox.askyesno(APP_TITLE, "将导出 %d 条成绩。%s确定继续吗？" % (
                    len(chosen), ("\n" + notice + "。\n") if notice else "\n")):
                return
            self._export_chosen(info, chosen, notice)

        if self.runner.start(work, on_done=checked, on_error=self._on_export_error,
                             on_cancel=self._on_export_cancelled):
            self._set_busy(True, "正在核对已选成绩…")

    def _export_chosen(self, info, chosen, notice):
        output_dir = filedialog.askdirectory(title="选择成绩包保存位置")
        if not output_dir:
            return
        include_replays = bool(self.include_replays.get())
        v1_compat = bool(self.v1_compat.get())
        beatmaps = self.beatmaps

        def work(runner):
            import core as core
            import pack as pack
            pack_name = pack.default_pack_name(info.player or "player")
            def progress(done, total, note):
                runner._report(done, total, "打包回放 " + note)
            result = core.export_scores(
                folder=info.folder, db=info.db, scores=chosen, output_dir=output_dir,
                pack_name=pack_name, include_replays=include_replays,
                player_name=info.player, scope="全部已选（%d 条）" % len(chosen),
                v1_compat=v1_compat, beatmaps=beatmaps, progress=progress,
                should_cancel=runner.cancelled.is_set,
            )
            # 通过同一个只读索引汇总，无须在主线程解压和重读刚生成的包。
            metadata = (beatmaps.export_subset({s.beatmap_md5 for s in chosen})
                        if beatmaps is not None else {})
            return result, len(metadata), sum(bool(it.get("beatmapset_id", 0) > 0)
                                               for it in metadata.values())

        self._set_busy(True, "正在生成成绩包…" + notice)
        self.log("开始导出 %d 条成绩（%s回放）…" % (len(chosen), "含" if include_replays else "不含"))
        self.runner.start(work, on_done=lambda data: self._on_export_done(data, notice),
                          on_error=self._on_export_error, on_cancel=self._on_export_cancelled)

    def _on_export_done(self, data, notice) -> None:
        import pack as pack
        result, known, with_set = data
        self._set_busy(False)
        self.progress.configure(value=0)
        self.set_status("成绩包已生成" + ("；" + notice if notice else ""), "#060")
        self.log("导出完成：%s（%d 条成绩 / %d 个谱面 / %d 个回放 / %s）"
                 % (result.path, result.score_count, result.beatmap_count,
                    result.replay_count, pack.pack_size_text(result.size_bytes)))
        info_line = "\n\n谱面信息：%d / %d 个谱面带曲名，其中 %d 个有官网编号。" % (
            known, result.beatmap_count, with_set)
        if known < result.beatmap_count:
            info_line += "\n（有 %d 个谱面在本机 Songs 里找不到，包里只能带 md5）" % (
                result.beatmap_count - known)
        if messagebox.askyesno(
            APP_TITLE,
            "成绩包已生成：\n%s\n\n%d 条成绩 · %d 个谱面 · %d 个回放 · %s%s\n\n"
            "要打开所在文件夹吗？"
            % (result.path, result.score_count, result.beatmap_count,
               result.replay_count, pack.pack_size_text(result.size_bytes), info_line),
        ):
            self._open_in_explorer(os.path.dirname(result.path))

    def _on_export_error(self, exc, detail) -> None:
        self._set_busy(False)
        self.progress.configure(value=0)
        if isinstance(exc, InterruptedError):
            self.set_status("已取消导出", "#a60")
            self.log("导出已取消。")
            return
        self.set_status("导出失败", "#a00")
        self.log("导出失败：%s" % exc)
        show_error(self.root, "导出失败", "导出失败：\n%s\n\n%s" % (exc, detail))

    def _on_export_cancelled(self) -> None:
        self._set_busy(False)
        self.progress.configure(value=0)
        self.set_status("已取消导出", "#a60")
        self.log("导出已取消，未生成成绩包。")

    # ------------------------------------------------------------------ #
    # 导入
    # ------------------------------------------------------------------ #
    def _on_pack_path_changed(self, *_args):
        self.loaded_pack = None
        self._invalidate_plan()
        self.pack_badge.configure(text="路径已更改，按回车读取", foreground="#666")

    def _pick_pack(self) -> None:
        if self.runner.busy:
            show_warning(self.root, APP_TITLE, "请等当前任务完成后再选择成绩包。")
            return
        chosen = filedialog.askopenfilename(
            title="选择成绩包",
            filetypes=[("成绩包", "*.zip"), ("所有文件", "*.*")],
        )
        if chosen:
            self.pack_path.set(os.path.normpath(chosen))
            self._load_pack()

    def _pick_pack_folder(self) -> None:
        if self.runner.busy:
            show_warning(self.root, APP_TITLE, "请等当前任务完成后再选择成绩包。")
            return
        chosen = filedialog.askdirectory(title="选择成绩包文件夹（含 manifest.json）")
        if chosen:
            self.pack_path.set(os.path.normpath(chosen))
            self._load_pack()

    def _load_pack(self) -> None:
        path = self.pack_path.get().strip()
        if not path:
            return
        if self.runner.busy:
            show_warning(self.root, APP_TITLE, "请等当前任务完成后再选择成绩包。")
            return
        self.pack_badge.configure(text="读取中…", foreground="#666")
        self._invalidate_plan()
        self.loaded_pack = None
        previous_root = getattr(self, "_extracted_root", None)
        self._extracted_root = None

        def work(runner):
            import pack as pack
            if previous_root:
                pack.cleanup_extracted(previous_root)
            if os.path.isdir(path):
                return pack.load_pack(path), None
            root = pack.extract_pack(path)
            try:
                return pack.load_pack(root), root
            except Exception:
                pack.cleanup_extracted(root)
                raise

        def done(result):
            if self.pack_path.get().strip() != path:
                _, extracted_root = result
                if extracted_root:
                    def cleanup():
                        import pack as pack
                        pack.cleanup_extracted(extracted_root)
                    self.runner.background(cleanup, lambda _: None)
                return
            self._on_pack_loaded(result)

        self.runner.start(work, on_done=done, on_error=self._on_pack_error)

    def _on_pack_loaded(self, result) -> None:
        import pack as pack
        loaded, extracted_root = result
        self.loaded_pack = loaded
        self._extracted_root = extracted_root

        self.pack_badge.configure(text="✔ " + pack.pack_summary(loaded), foreground="#060")
        self.log("已读取成绩包：%s" % pack.pack_summary(loaded))
        for warning in loaded.warnings:
            self.log("  ⚠ " + warning)

        if self.folder_info and self.folder_info.ok:
            self.filter_hint.configure(
                text="目标机玩家：%s" % (self.folder_info.player or "未知")
            )
        self.set_status("成绩包已读取，可以点「预演」了", "#060")

    def _on_pack_error(self, exc, detail) -> None:
        self.loaded_pack = None          # 旧包不能继续用
        self._invalidate_plan()
        self.pack_badge.configure(text="✘ " + str(exc).splitlines()[0], foreground="#a00")
        self.log("成绩包读取失败：%s" % exc)
        show_error(self.root, "成绩包读取失败", "成绩包读取失败：\n%s\n\n%s" % (exc, detail))

    def _invalidate_plan(self) -> None:
        """使已完成和正在后台计算的旧计划同时失效。"""
        self._plan_generation += 1
        self.current_plan = None
        if hasattr(self, "import_button"):
            self.import_button.configure(state="disabled")
        if self._missing_plan is not None:
            self._missing_plan = None
            self._display_missing([])

    def _on_conflict_change(self, _event=None) -> None:
        self._invalidate_plan()

    def _do_preview(self) -> None:
        if self.runner.busy:
            show_warning(self.root, APP_TITLE, "请等当前任务完成后再预演。")
            return
        if not self._require_folder():
            return
        if self.loaded_pack is None:
            show_warning(self.root, APP_TITLE, "请先选择成绩包。")
            return

        pack_data = self.loaded_pack
        folder = self.folder.get().strip()
        players = (self.folder_info.player,) if self.filter_players.get() and self.folder_info.player else ()
        policy_index = max(0, min(self.conflict_combo.current(), 2))
        beatmaps = self.beatmaps
        generation = self._plan_generation
        self.current_plan = None
        self.import_button.configure(state="disabled")

        def work(runner):
            import core as core
            import merge as merge
            filters = merge.FilterOptions(players=players)
            policy = (merge.CONFLICT_KEEP_TARGET, merge.CONFLICT_USE_SOURCE,
                      merge.CONFLICT_SKIP)[policy_index]
            plan = core.prepare_import(
                pack=pack_data, folder=folder, filters=filters,
                conflict_policy=policy, beatmaps=beatmaps,
            )
            items = core.resolve_missing_beatmaps(
                plan, pack=pack_data, beatmaps=beatmaps, net_cache=self._lookup_cache()
            ) if plan.missing_beatmaps else []
            return plan, items

        def done(result):
            if generation != self._plan_generation:
                self._set_busy(False)
                self.set_status("预演条件已改变，请重新预演。", "#a60")
                return
            self._on_preview_done(*result)

        self._set_busy(True, "正在预演…")
        self.runner.start(work, on_done=done,
                          on_error=self._on_preview_error)

    def _on_preview_done(self, plan: merge.MergePlan, missing_items) -> None:
        import merge as merge
        self._set_busy(False)
        self.current_plan = plan
        self.set_status("预演完成", "#060")

        lines = [merge.summarize_plan(plan), ""]
        if plan.new_count:
            lines.append("── 将新增的成绩（前 30 条） ──")
            for score in plan.new_scores[:30]:
                name = (self.beatmaps.short_name_of(score.beatmap_md5)
                        if self.beatmaps is not None else score.beatmap_md5[:12])
                lines.append("  + %-48s %9s  %.2f%%  %s  %s"
                             % (name[:48], "{:,}".format(score.total_score),
                                score.accuracy, score.mods_text or "-",
                                score.play_time_text()))
            if plan.new_count > 30:
                lines.append("  … 还有 %d 条" % (plan.new_count - 30))
            lines.append("")
        if plan.conflicts:
            lines.append("── 冲突成绩（键相同但内容不同，前 10 条） ──")
            for source_score, target_score in plan.conflicts[:10]:
                name = (self.beatmaps.short_name_of(source_score.beatmap_md5)
                        if self.beatmaps is not None else source_score.beatmap_md5[:12])
                lines.append("  ! %-40s 包内 %s / 目标 %s"
                             % (name[:40], "{:,}".format(source_score.total_score),
                                "{:,}".format(target_score.total_score)))
            lines.append("")
        if plan.missing_beatmaps:
            lines.append("── 本机缺失的谱面（成绩会写入，但需导入谱面后才显示） ──")
            for index, item in enumerate(missing_items[:20], start=1):
                lines.append("  %d. %s" % (index, item.display_name))
                detail = ["影响 %d 条成绩" % item.score_count]
                if item.mode_text:
                    detail.insert(0, "模式 %s" % item.mode_text)
                lines.append("     " + " · ".join(detail))
                if item.best_url:
                    lines.append("     %s" % item.best_url)
                else:
                    lines.append("     md5: %s（可在「缺失谱面」页联网查询）" % item.md5)
            if len(missing_items) > 20:
                lines.append("  … 还有 %d 个，详见「缺失谱面」页" % (len(missing_items) - 20))
            lines.append("")
            lines.append("提示：切到「缺失谱面」页可以一键复制全部链接 / 导出 CSV。")
            lines.append("")

        report = "\n".join(lines)
        self._write_report(report)
        self.log("预演：新增 %d / 重复 %d / 冲突 %d / 过滤 %d"
                 % (plan.new_count, plan.duplicate_count, plan.conflict_count,
                    plan.filtered_count))

        # v3：同步刷新「缺失谱面」页
        self._missing_plan = plan
        self._display_missing(missing_items)
        if plan.missing_beatmaps:
            self.log("本机缺失 %d 个谱面，详见「缺失谱面」页。" % len(plan.missing_beatmaps))

        if plan.is_noop:
            self.import_button.configure(state="disabled")
            show_warning(self.root, APP_TITLE,
                         "目标库已经是这个成绩包的内容，没有需要写入的东西。")
        else:
            self.import_button.configure(state="normal")

    def _on_preview_error(self, exc, detail) -> None:
        self._set_busy(False)
        self.set_status("预演失败", "#a00")
        self.log("预演失败：%s" % exc)
        show_error(self.root, "预演失败", "预演失败：\n%s\n\n%s" % (exc, detail))

    def _do_import(self) -> None:
        if not self._require_folder():
            return
        if self.loaded_pack is None or self.current_plan is None:
            show_warning(self.root, APP_TITLE, "请先点「预演」看一遍结果。")
            return

        info = self.folder_info
        if info is not None and info.process_state == "running":
            show_error(
                self.root,
                APP_TITLE,
                "osu! 正在运行。\n\n请完全退出游戏后再导入，\n"
                "否则游戏退出时会覆盖刚写入的成绩。",
            )
            return

        plan = self.current_plan
        confirmed = messagebox.askyesno(
            APP_TITLE,
            "即将写入目标机：\n\n"
            "  新增成绩：%d 条\n  覆盖冲突：%d 条\n  复制回放：%d 个\n\n"
            "写入前会自动备份 scores.db。\n目标：%s\n\n确定继续吗？"
            % (plan.new_count, plan.replace_count, len(plan.replay_actions),
               self.folder.get().strip()),
        )
        if not confirmed:
            return

        pack_data = self.loaded_pack
        folder = self.folder.get().strip()

        def work(runner):
            import core as core
            def progress(done, total, note):
                runner._report(done, total, "复制回放 " + note)

            return core.execute_import(
                pack=pack_data, folder=folder, plan=plan,
                progress=progress,
                should_cancel=lambda: runner.cancelled.is_set(),
            )

        self._set_busy(True, "正在写入…")
        self.log("开始导入…")
        self.runner.start(work, on_done=self._on_import_done,
                          on_error=self._on_import_error)

    def _on_import_done(self, outcome: core.ImportOutcome) -> None:
        self._set_busy(False)
        self.progress.configure(value=0)

        if not outcome.success:
            self.set_status("导入未完成", "#a00")
            self.log("导入未完成：%s" % outcome.message)
            show_error(self.root, "导入未完成", outcome.message)
            return

        for warning in outcome.warnings:
            self.log("  ⚠ " + warning)

        self.set_status("导入完成", "#060")
        lines = [
            outcome.message,
            "",
            "新增成绩：%d 条" % outcome.added,
            "覆盖成绩：%d 条" % outcome.replaced,
            "复制回放：%d 个" % outcome.replays_copied,
        ]
        if outcome.replays_failed:
            lines.append("复制失败的回放：%d 个" % len(outcome.replays_failed))
            for name, reason in outcome.replays_failed[:10]:
                lines.append("  - %s：%s" % (name, reason))
        if outcome.backup_path:
            lines.append("")
            lines.append("备份文件：%s" % outcome.backup_path)
        lines.append("目标库现有成绩：%d 条" % outcome.final_total)
        report = "\n".join(lines)
        self._write_report(report)
        self.log("导入完成：新增 %d，覆盖 %d，回放 %d"
                 % (outcome.added, outcome.replaced, outcome.replays_copied))

        # 刷新界面状态
        self._load_folder()
        self.import_button.configure(state="disabled")
        self.current_plan = None

        show_text(self.root, "导入完成", report, icon="info")

    def _on_import_error(self, exc, detail) -> None:
        self._set_busy(False)
        self.progress.configure(value=0)
        self.set_status("导入失败", "#a00")
        self.log("导入失败：%s" % exc)
        show_error(self.root, "导入失败", "导入失败：\n%s\n\n%s" % (exc, detail))

    # ------------------------------------------------------------------ #
    # 备份
    # ------------------------------------------------------------------ #
    def _refresh_backups(self) -> None:
        self._ensure_tab(self.tab_backup)
        self._backup_generation += 1
        generation = self._backup_generation
        folder = self.folder.get().strip()
        children = self.backup_tree.get_children()
        if children:
            self.backup_tree.delete(*children)
        if not folder:
            return

        def show(items):
            def append(start=0):
                if generation != self._backup_generation or folder != self.folder.get().strip():
                    return
                for backup in items[start:start + 100]:
                    self.backup_tree.insert("", "end", values=(
                        backup.created_text, backup.size_text, backup.md5[:12],
                        os.path.basename(backup.path)))
                if start + 100 < len(items):
                    self.root.after(1, append, start + 100)
            append()
        def work():
            from safety import list_backups
            return list_backups(folder)
        self.runner.background(work, show)

    def _selected_backup_path(self) -> Optional[str]:
        selection = self.backup_tree.selection()
        if not selection:
            return None
        values = self.backup_tree.item(selection[0], "values")
        if not values:
            return None
        folder = self.folder.get().strip()
        from safety import backup_dir_path
        return os.path.join(backup_dir_path(folder), values[3])

    def _do_restore(self) -> None:
        if not self._require_folder():
            return
        path = self._selected_backup_path()
        if not path:
            show_warning(self.root, APP_TITLE, "请先在列表里选一个备份。")
            return
        if not messagebox.askyesno(
            APP_TITLE,
            "确定要用这个备份覆盖当前的 scores.db 吗？\n\n%s\n\n"
            "（还原前会自动把当前文件再备份一份）" % os.path.basename(path),
        ):
            return

        folder = self.folder.get().strip()

        def work(runner):
            import safety as safety
            return safety.restore_backup(folder, path)

        def done(safety_backup):
            self.set_status("还原完成", "#060")
            self.log("已还原备份：%s" % os.path.basename(path))
            if safety_backup:
                self.log("还原前的自动备份：%s" % safety_backup)
            self._load_folder()
            self._refresh_backups()
            messagebox.showinfo(APP_TITLE, "还原完成。")

        def failed(exc, detail):
            self.set_status("还原失败", "#a00")
            self.log("还原失败：%s" % exc)
            show_error(self.root, "还原失败", "还原失败：\n%s\n\n%s" % (exc, detail))

        self._set_busy(True, "正在还原…")
        self.runner.start(work, on_done=done, on_error=failed)

    def _do_delete_backup(self) -> None:
        if not self._require_folder():
            return
        path = self._selected_backup_path()
        if not path:
            show_warning(self.root, APP_TITLE, "请先在列表里选一个备份。")
            return
        if not messagebox.askyesno(
            APP_TITLE,
            "确定要永久删除这个备份吗？\n\n%s\n\n"
            "只删除备份文件本身，不影响当前的 scores.db。" % os.path.basename(path),
        ):
            return
        def done(_result):
            self.log("已删除备份：%s" % os.path.basename(path))
            self.set_status("已删除备份", "#060")
            self._refresh_backups()

        def failed(exc, _detail):
            self._refresh_backups()
            if isinstance(exc, FileNotFoundError):
                show_warning(self.root, APP_TITLE, "这个备份文件已经不在了，列表已刷新。")
            else:
                show_error(self.root, "删除备份失败", "删除备份失败：\n%s" % exc)

        self.runner.start(lambda runner: os.unlink(path), on_done=done, on_error=failed)

    def _open_backup_dir(self) -> None:
        folder = self.folder.get().strip()
        if not folder:
            show_warning(self.root, APP_TITLE, "请先选择 osu! 文件夹。")
            return
        def work():
            from safety import backup_dir_path
            directory = backup_dir_path(folder)
            return directory if os.path.isdir(directory) else ""
        def done(directory):
            if directory:
                self._open_in_explorer(directory)
            else:
                show_warning(self.root, APP_TITLE, "还没有任何备份。")
        self.runner.background(work, done)

    # ------------------------------------------------------------------ #
    # 缺失谱面（v3）
    # ------------------------------------------------------------------ #
    def _lookup_cache(self) -> "lookup.LookupCache":
        import beatmap_lookup as lookup
        return lookup.LookupCache(self._cache_file("beatmap_lookup.json"))

    def _display_missing(self, items) -> None:
        """分批替换 Treeview 中的条目，让大成绩包的预演仍可交互。"""
        self._ensure_tab(self.tab_missing)
        self._missing_generation += 1
        generation = self._missing_generation
        self.missing_items = items
        with_name = sum(item.has_name for item in items)
        with_set = sum(bool(item.beatmapset_id) for item in items)
        self.lookup_button.configure(state="normal" if with_name < len(items) else "disabled")
        if items:
            label = "共 %d 个缺失谱面：%d 个已知曲名，%d 个有官网编号" % (
                len(items), with_name, with_set)
        else:
            label = ("本机没有缺失的谱面" if self._missing_plan is not None
                     else "暂无数据（先到「导入」页点预演）")
        self.missing_count_label.configure(text=label, foreground="#060" if self._missing_plan else "#666")
        old_rows = self.missing_tree.get_children()

        def draw(offset=0, removed=0):
            if generation != self._missing_generation:
                return
            if removed < len(old_rows):
                self.missing_tree.delete(*old_rows[removed:removed + 200])
                self.root.after(1, draw, offset, removed + 200)
                return
            batch = items[offset:offset + 100]
            for index, item in enumerate(batch, offset + 1):
                tags = ("unknown",) if not item.has_name else (() if item.beatmapset_id else ("noset",))
                self.missing_tree.insert(
                    "", "end", iid=item.md5, tags=tags,
                    values=(index, item.title or "（未知）", item.version or "—",
                            item.mode_text or "—", item.score_count, item.beatmapset_id or "—",
                            item.source_text, item.best_url or "（无，可联网查询）"),
                )
            if offset + len(batch) < len(items):
                self.root.after(1, draw, offset + len(batch), removed)

        draw()

    def _selected_missing(self) -> list:
        return [self.missing_tree.item(iid, "values")
                for iid in self.missing_tree.selection()]

    def _open_selected_missing(self) -> None:
        selection = self.missing_tree.selection()
        if not selection:
            show_warning(self.root, APP_TITLE, "请先在列表里选中一个谱面。")
            return
        item = next((entry for entry in self.missing_items
                     if entry.md5 == selection[0]), None)
        if item is None or not item.best_url:
            show_warning(self.root, APP_TITLE,
                         "这个谱面还没有官网链接。\n先点「联网查询缺失谱面」试试。")
            return
        self._open_url(item.best_url)

    def _copy_missing_links(self) -> None:
        items = self.missing_items

        def work():
            links = [item.best_url for item in items]
            links = [url for url in links if url]
            return "\n".join(links), len(links)

        def done(result):
            text, count = result
            if not count:
                show_warning(self.root, APP_TITLE, "还没有任何官网链接可复制。")
                return
            self._to_clipboard(text)
            self.log("已复制 %d 个谱面链接到剪贴板。" % count)
            self.set_status("已复制 %d 个链接" % count, "#060")

        self.runner.background(work, done)

    def _copy_missing_text(self) -> None:
        items = self.missing_items
        if not items:
            show_warning(self.root, APP_TITLE, "还没有缺失谱面清单。")
            return

        def done(text):
            self._to_clipboard(text)
            self.log("已复制缺失谱面清单（%d 个）。" % len(items))
            self.set_status("已复制清单", "#060")

        def work():
            from core import missing_beatmaps_text
            return missing_beatmaps_text(items)
        self.runner.background(work, done)

    def _save_missing_csv(self) -> None:
        if not self.missing_items:
            show_warning(self.root, APP_TITLE, "还没有缺失谱面清单。")
            return
        path = filedialog.asksaveasfilename(
            title="保存缺失谱面清单",
            defaultextension=".csv",
            initialfile="osu-缺失谱面-%s.csv" % time.strftime("%Y%m%d-%H%M%S"),
            filetypes=[("CSV 文件", "*.csv"), ("文本文件", "*.txt")],
        )
        if not path:
            return
        items = self.missing_items

        def work():
            with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                from core import missing_beatmaps_csv
                handle.write(missing_beatmaps_csv(items))

        def done(_):
            self.log("缺失谱面清单已保存：%s" % path)
            self.set_status("清单已保存", "#060")
            if messagebox.askyesno(APP_TITLE, "清单已保存：\n%s\n\n要打开所在文件夹吗？" % path):
                self._open_in_explorer(os.path.dirname(path))

        def failed(exc, detail):
            show_error(self.root, APP_TITLE, "保存失败：%s" % exc)

        self.runner.background(work, done, failed)

    def _do_lookup_missing(self) -> None:
        if not self.missing_items:
            show_warning(self.root, APP_TITLE, "还没有缺失谱面，先到「导入」页点预演。")
            return
        todo = [item.md5 for item in self.missing_items if not item.has_name]
        if not todo:
            show_warning(self.root, APP_TITLE, "所有缺失谱面都已经有曲名了，无需联网。")
            return
        if not messagebox.askyesno(
            APP_TITLE,
            "将通过社区镜像（catboy.best，osu! API 兼容）查询 %d 个谱面的名称与编号。\n\n"
            "只发送谱面 md5，不发送任何账号或文件内容。\n"
            "查询结果会缓存在本地，之后不再重复请求。\n\n"
            "继续吗？" % len(todo),
        ):
            return

        items = self.missing_items
        generation = self._missing_generation

        def work(runner):
            import core as core
            def progress(done, total, note):
                runner._report(done, total, "查询 " + note[:8] + "…")

            return core.lookup_missing_beatmaps(
                items, cache=self._lookup_cache(), progress=progress,
                should_cancel=lambda: runner.cancelled.is_set(),
            )

        self._set_busy(True, "正在联网查询缺失谱面…")
        self.log("开始联网查询 %d 个缺失谱面…" % len(todo))
        def done(results):
            if generation == self._missing_generation:
                self._on_lookup_done(results)
            else:
                self._set_busy(False)

        self.runner.start(work, on_done=done, on_error=self._on_lookup_error,
                          on_cancel=lambda: self._set_busy(False, "已取消联网查询"))

    def _on_lookup_done(self, results) -> None:
        self._set_busy(False)
        self.progress.configure(value=0)
        found = len(results or {})
        self.log("联网查询完成：%d 个谱面查到信息。" % found)
        self.set_status("联网查询完成", "#060")
        self._display_missing(self.missing_items)
        if not found:
            show_warning(
                self.root, APP_TITLE,
                "一个都没查到。\n\n可能原因：网络不可用、镜像暂时故障，\n"
                "或者这些谱面未提交到官网（本地自制谱）。",
            )

    def _on_lookup_error(self, exc, detail) -> None:
        self._set_busy(False)
        self.progress.configure(value=0)
        self.set_status("联网查询失败", "#a00")
        self.log("联网查询失败：%s" % exc)
        show_error(self.root, APP_TITLE, "联网查询失败：\n%s\n\n%s" % (exc, detail))

    # ------------------------------------------------------------------ #
    # 杂项
    # ------------------------------------------------------------------ #
    def shutdown(self):
        self._folder_generation += 1
        self._ui_ready.set()
        self._filter_generation += 1
        self._backup_generation += 1
        self._missing_generation += 1
        for callback in (self._log_after, self._folder_after):
            if callback is not None:
                self.root.after_cancel(callback)
        self._log_after = self._folder_after = None
        if self._search_after is not None:
            self.root.after_cancel(self._search_after)
            self._search_after = None
        if self._scan_cancel is not None:
            self._scan_cancel.set()
        self.runner.cancel()
        if self.runner.pump_id is not None:
            self.root.after_cancel(self.runner.pump_id)
            self.runner.pump_id = None

    def _cache_file(self, name: str) -> str:
        return os.path.join(self.cache_dir, name)

    def _to_clipboard(self, text: str) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
        except tk.TclError:
            pass

    def _open_url(self, url: str) -> None:
        if not url:
            return
        def work():
            import webbrowser
            webbrowser.open(url)
        self.runner.background(work, lambda _: self.log("已在浏览器打开：%s" % url),
                               lambda exc, _: show_error(self.root, APP_TITLE,
                                                         "打开链接失败：%s\n%s" % (exc, url)))

    def _write_report(self, text: str) -> None:
        self.report_text.configure(state="normal")
        self.report_text.delete("1.0", "end")
        self.report_text.insert("1.0", text)
        self.report_text.configure(state="disabled")

    def _show_report(self) -> None:
        self.notebook.select(self.tab_import)

    def _open_in_explorer(self, path: str) -> None:
        def work():
            if os.name == "nt":
                os.startfile(path)  # noqa: S606
            else:
                import subprocess
                subprocess.Popen(["xdg-open", path])
        self.runner.background(work, lambda _: None)


# --------------------------------------------------------------------------- #
def main() -> int:
    if sys.version_info < (3, 9):
        print("需要 Python 3.9 或更高版本，当前：%s" % sys.version.split()[0])
        return 1

    root = tk.Tk()
    try:
        style = ttk.Style()
        if "winnative" in style.theme_names():
            style.theme_use("winnative")
    except tk.TclError:
        pass

    app = SyncApp(root)

    def on_close() -> None:
        if app.runner.busy:
            if not messagebox.askyesno(APP_TITLE, "还有任务在跑，确定要退出吗？"):
                return
        app.shutdown()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
