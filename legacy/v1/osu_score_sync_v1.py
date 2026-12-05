# -*- coding: utf-8 -*-
"""osu!stable 本地成绩同步工具 v1 —— 图形界面（tkinter，零第三方依赖）。

三个 Tab：
    导出   选 osu! 目录 -> 预览成绩 -> 打包成 zip
    导入   选成绩包 -> 预演 -> 执行融合
    备份   查看/还原/删除备份

所有耗时操作都在后台线程里跑，主线程只负责刷界面。
线程与界面之间只通过 queue.Queue 通信，绝不跨线程直接碰控件。
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
import tkinter as tk
import traceback
from tkinter import filedialog, messagebox, ttk

import core_v1 as core
import merge_v1 as merge
import pack_v1 as pack
import safety_v1 as safety
from merge_v1 import FilterOptions
from osu_db_v1 import ticks_to_datetime

APP_TITLE = "osu!stable 本地成绩同步工具 v1"
VERSION_TEXT = "v1"
CONFLICT_LABELS = {
    merge.CONFLICT_KEEP_TARGET: "保留目标机已有成绩（推荐）",
    merge.CONFLICT_USE_SOURCE: "用成绩包里的覆盖目标",
    merge.CONFLICT_SKIP: "冲突只报告，不写入",
}


# --------------------------------------------------------------------------- #
# 后台任务框架
# --------------------------------------------------------------------------- #
class TaskRunner:
    """把函数丢到后台线程跑，结果/进度/异常通过队列回到界面。"""

    def __init__(self, root: tk.Misc) -> None:
        self.root = root
        self.queue: "queue.Queue[tuple]" = queue.Queue()
        self.thread: threading.Thread | None = None
        self.cancelled = threading.Event()
        self._pump()

    # ---- 对外 ---- #
    @property
    def busy(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self, func, on_done=None, on_error=None, on_progress=None) -> bool:
        if self.busy:
            messagebox.showinfo(APP_TITLE, "还有任务在跑，请等它结束。")
            return False
        self.cancelled.clear()
        self.thread = threading.Thread(
            target=self._run, args=(func, on_done, on_error, on_progress), daemon=True
        )
        self.thread.start()
        return True

    def cancel(self) -> None:
        self.cancelled.set()

    # ---- 内部 ---- #
    def _report(self, done, total, note) -> None:
        self.queue.put(("progress", done, total, note))

    def _run(self, func, on_done, on_error, on_progress) -> None:
        try:
            result = func(self)
            self.queue.put(("done", result, on_done))
        except InterruptedError:
            self.queue.put(("cancelled",))
        except Exception as exc:  # noqa: BLE001
            self.queue.put(("error", exc, traceback.format_exc(), on_error))

    def _pump(self) -> None:
        try:
            while True:
                message = self.queue.get_nowait()
                kind = message[0]
                if kind == "progress":
                    _done, total, note = message[1], message[2], message[3]
                    self._progress_hook(_done, total, note)
                elif kind == "done":
                    _k, result, callback = message
                    self._progress_hook(-1, -1, "")
                    if callback is not None:
                        callback(result)
                elif kind == "cancelled":
                    self._progress_hook(-1, -1, "")
                elif kind == "error":
                    _k, exc, detail, callback = message
                    self._progress_hook(-1, -1, "")
                    if callback is not None:
                        callback(exc, detail)
                    else:
                        messagebox.showerror(APP_TITLE, "%s\n\n%s" % (exc, detail))
        except queue.Empty:
            pass
        self.root.after(80, self._pump)

    # 由主窗口挂接
    def _progress_hook(self, done, total, note) -> None:
        hook = getattr(self.root, "on_task_progress", None)
        if callable(hook):
            hook(done, total, note)


# --------------------------------------------------------------------------- #
# 主窗口
# --------------------------------------------------------------------------- #
class SyncApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1080x720")
        self.root.minsize(940, 620)

        self.runner = TaskRunner(root)
        root.on_task_progress = self._on_progress

        # 状态
        self.folder = tk.StringVar(value="")
        self.folder_info: core.OsuFolderInfo | None = None
        self.db = None
        self.beatmaps = None
        self.all_scores: list = []
        self.visible_scores: list = []

        self.pack_path = tk.StringVar(value="")
        self.loaded_pack: pack.LoadedPack | None = None
        self.current_plan: merge.MergePlan | None = None

        self.include_replays = tk.BooleanVar(value=False)   # 用户要求：默认仅成绩
        self.conflict_policy = tk.StringVar(value=merge.CONFLICT_KEEP_TARGET)
        self.filter_players = tk.BooleanVar(value=False)    # 用户要求：默认不过滤

        self._build_ui()
        self._auto_detect()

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
        ttk.Button(row, text="自动探测", width=10, command=self._auto_detect).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="读取", width=7, command=self._load_folder).pack(side="left", padx=(6, 0))

        info = ttk.Frame(frame)
        info.pack(fill="x", pady=(8, 0))
        self.folder_badge = ttk.Label(info, text="尚未选择 osu! 文件夹", foreground="#666")
        self.folder_badge.pack(side="left")

        self.process_label = ttk.Label(info, text="", foreground="#666")
        self.process_label.pack(side="right")

    def _build_tabs(self) -> None:
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=4)
        self.tab_export = ttk.Frame(self.notebook, padding=8)
        self.tab_import = ttk.Frame(self.notebook, padding=8)
        self.tab_backup = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(self.tab_export, text="  导出（打包）  ")
        self.notebook.add(self.tab_import, text="  导入（融合）  ")
        self.notebook.add(self.tab_backup, text="  备份与回滚  ")
        self._build_export_tab()
        self._build_import_tab()
        self._build_backup_tab()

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

        row2 = ttk.Frame(options)
        row2.pack(fill="x", pady=(8, 0))
        ttk.Checkbutton(row2, text="包含回放文件（体积约 10 MB；不勾选则只有排行榜成绩，约 150 KB）",
                        variable=self.include_replays).pack(side="left")

        row3 = ttk.Frame(options)
        row3.pack(fill="x", pady=(8, 0))
        ttk.Button(row3, text="全选", width=8,
                   command=lambda: self._select_all_export(True)).pack(side="left")
        ttk.Button(row3, text="全不选", width=9,
                   command=lambda: self._select_all_export(False)).pack(side="left", padx=(6, 0))
        self.export_count_label = ttk.Label(row3, text="已选 0 条")
        self.export_count_label.pack(side="left", padx=(12, 0))
        ttk.Button(row3, text="生成成绩包…", command=self._do_export).pack(side="right")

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

        self.export_selected: set = set()
        self._iid_identity: dict = {}

    # ---------------- 导入 Tab ---------------- #
    def _build_import_tab(self) -> None:
        source = ttk.LabelFrame(self.tab_import, text="成绩包", padding=(10, 8))
        source.pack(fill="x")

        row = ttk.Frame(source)
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.pack_path).pack(side="left", fill="x", expand=True)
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
                             values=list(CONFLICT_LABELS.values()))
        combo.current(0)
        combo.pack(side="left")
        combo.bind("<<ComboboxSelected>>", self._on_conflict_change)
        self.conflict_combo = combo

        row3 = ttk.Frame(opts)
        row3.pack(fill="x", pady=(8, 0))
        self.filter_check = ttk.Checkbutton(
            row3, text="只导入与目标机相同玩家名的成绩", variable=self.filter_players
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

    # ---------------- 备份 Tab ---------------- #
    def _build_backup_tab(self) -> None:
        bar = ttk.Frame(self.tab_backup)
        bar.pack(fill="x")
        ttk.Button(bar, text="刷新列表", command=self._refresh_backups).pack(side="left")
        ttk.Button(bar, text="还原选中备份", command=self._do_restore).pack(side="left", padx=(8, 0))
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

        log_frame = ttk.LabelFrame(self.root, text="日志", padding=(6, 4))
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
        self.log_text.see("end")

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
        self.runner.cancel()
        self.set_status("正在取消…", "#a00")

    def _set_busy(self, busy: bool, text: str = "") -> None:
        if busy:
            self.set_status(text or "处理中…", "#005")
        self.cancel_button.configure(state="normal" if busy else "disabled")

    def _require_folder(self) -> bool:
        if self.folder_info is None or not self.folder_info.ok or self.db is None:
            messagebox.showwarning(APP_TITLE, "请先选择一个有效的 osu! 文件夹并点「读取」。")
            return False
        return True

    # ------------------------------------------------------------------ #
    # 文件夹
    # ------------------------------------------------------------------ #
    def _pick_folder(self) -> None:
        chosen = filedialog.askdirectory(title="选择 osu!stable 安装目录（含 scores.db）")
        if chosen:
            self.folder.set(os.path.normpath(chosen))
            self._load_folder()

    def _auto_detect(self) -> None:
        candidates = safety.find_osu_folder([self.folder.get()] if self.folder.get() else None)
        if not candidates:
            self.folder_badge.configure(text="没找到 osu! 目录，请手动选择", foreground="#a00")
            return
        best = candidates[0]
        self.folder.set(best.folder)
        if len(candidates) > 1:
            self.log("探测到 %d 个候选目录，已选最可信的：%s" % (len(candidates), best.folder))
        self._load_folder()

    def _load_folder(self) -> None:
        folder = self.folder.get().strip()
        if not folder:
            return
        self.set_status("正在读取 scores.db …", "#005")
        self.folder_badge.configure(text="读取中…", foreground="#666")

        def work(runner):
            return core.inspect_osu_folder(folder)

        self.runner.start(work, on_done=self._on_folder_loaded,
                          on_error=self._on_folder_error)

    def _on_folder_loaded(self, info: core.OsuFolderInfo) -> None:
        self.folder_info = info
        if not info.ok:
            self.folder_badge.configure(text="✘ " + info.error, foreground="#a00")
            self.process_label.configure(text="")
            self.set_status("读取失败", "#a00")
            self.log("读取失败：%s" % info.error)
            return

        self.db = info.db
        self.all_scores = list(info.db.all_scores())
        self.folder_badge.configure(text="✔ " + info.badge_text, foreground="#060")
        self.process_label.configure(
            text=info.process_text,
            foreground="#a00" if info.process_state == "running" else "#666",
        )
        self.set_status("已读取 scores.db", "#060")
        self.log("已加载：%s" % info.badge_text)

        self._refresh_export_table()
        self._refresh_backups()

        # 后台补谱面名（有缓存时几乎瞬间完成）
        self._load_beatmaps_async()

    def _on_folder_error(self, exc, detail) -> None:
        self.folder_badge.configure(text="✘ 读取异常", foreground="#a00")
        self.set_status("读取异常", "#a00")
        self.log("读取异常：%s" % exc)
        messagebox.showerror(APP_TITLE, "读取 osu! 文件夹失败：\n%s" % exc)

    def _cache_path(self) -> str:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache")
        return os.path.join(base, "beatmap_md5.json")

    def _load_beatmaps_async(self) -> None:
        folder = self.folder.get().strip()
        cache_path = self._cache_path()

        def work(runner):
            def progress(done, total, note):
                runner._report(done, total, "扫描谱面 " + note)

            return core.build_beatmap_index(
                folder, cache_path, progress=progress,
                should_cancel=lambda: runner.cancelled.is_set(),
            )

        self.set_status("正在扫描谱面（首次较慢，之后走缓存）…", "#005")
        self.runner.start(work, on_done=self._on_beatmaps_loaded)

    def _on_beatmaps_loaded(self, index) -> None:
        self.beatmaps = index
        self.set_status("谱面索引就绪（%d 个）" % len(index), "#060")
        self.log("谱面索引：%d 个谱面（缓存命中 %d，新算 %d）"
                 % (len(index), index.cache_hits, index.cache_misses))
        self._refresh_export_table()

    # ------------------------------------------------------------------ #
    # 导出
    # ------------------------------------------------------------------ #
    def _filtered_scores(self) -> list:
        scope = self.scope_var.get()
        if scope == "all":
            return list(self.all_scores)
        days = 30 if scope == "days30" else 7
        import datetime as dt

        from osu_db_v1 import datetime_to_ticks

        now_utc = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        cutoff = datetime_to_ticks(now_utc - dt.timedelta(days=days))
        return [s for s in self.all_scores if s.ticks >= cutoff]

    def _refresh_export_table(self) -> None:
        if not hasattr(self, "export_tree"):
            return
        # 记住当前勾选，刷新后按「成绩身份」恢复，避免异步加载谱面名时丢失勾选
        previously_selected = {
            self._iid_identity.get(iid) for iid in self.export_selected
        }
        previously_selected.discard(None)

        for item in self.export_tree.get_children():
            self.export_tree.delete(item)
        self.export_selected.clear()
        self._iid_identity = {}

        if not self.all_scores:
            self.export_count_label.configure(text="已选 0 条")
            return

        scores = self._filtered_scores()
        scores.sort(key=lambda s: s.ticks, reverse=True)
        self.visible_scores = scores

        replay_names = set()
        if self.folder_info and self.folder_info.ok:
            replay_dir = safety.replay_dir_path(self.folder_info.folder)
            if os.path.isdir(replay_dir):
                try:
                    replay_names = {
                        n.lower() for n in os.listdir(replay_dir) if n.lower().endswith(".osr")
                    }
                except OSError:
                    replay_names = set()

        for score in scores:
            name = (self.beatmaps.short_name_of(score.beatmap_md5)
                    if self.beatmaps is not None
                    else score.beatmap_md5[:12] + "…")
            has_replay = score.replay_filename.lower() in replay_names
            tags = () if (self.beatmaps is None or self.beatmaps.get(score.beatmap_md5)) else ("missing",)
            iid = str(id(score))
            self._iid_identity[iid] = score.key
            checked = score.key in previously_selected
            if checked:
                self.export_selected.add(iid)
            self.export_tree.insert(
                "", "end", iid=iid,
                values=(
                    "☑" if checked else "☐", name, "{:,}".format(score.total_score),
                    "%.2f%%" % score.accuracy, score.mods_text,
                    score.play_time_text(), "有" if has_replay else "—",
                ),
                tags=tags,
            )
        self.export_count_label.configure(
            text="已选 %d 条（共 %d 条）" % (len(self.export_selected), len(scores))
        )

    def _on_export_click(self, event) -> None:
        row = self.export_tree.identify_row(event.y)
        column = self.export_tree.identify_column(event.x)
        if not row or column != "#1":
            return
        self._toggle_row(row)

    def _toggle_row(self, iid: str) -> None:
        values = list(self.export_tree.item(iid, "values"))
        if not values:
            return
        if iid in self.export_selected:
            self.export_selected.discard(iid)
            values[0] = "☐"
        else:
            self.export_selected.add(iid)
            values[0] = "☑"
        self.export_tree.item(iid, values=values)
        self.export_count_label.configure(
            text="已选 %d 条（共 %d 条）" % (len(self.export_selected), len(self.visible_scores))
        )

    def _select_all_export(self, selected: bool) -> None:
        self.export_selected.clear()
        for iid in self.export_tree.get_children():
            values = list(self.export_tree.item(iid, "values"))
            values[0] = "☑" if selected else "☐"
            self.export_tree.item(iid, values=values)
            if selected:
                self.export_selected.add(iid)
        self.export_count_label.configure(
            text="已选 %d 条（共 %d 条）" % (len(self.export_selected), len(self.visible_scores))
        )

    def _do_export(self) -> None:
        if not self._require_folder():
            return
        if not self.export_selected:
            messagebox.showinfo(APP_TITLE, "还没有选中任何成绩。\n点每行最左边的「☐」可以勾选。")
            return

        chosen_scores = [s for s in self.visible_scores if str(id(s)) in self.export_selected]
        if not chosen_scores:
            messagebox.showinfo(APP_TITLE, "选中的成绩不在当前范围内，请刷新后重试。")
            return

        output_dir = filedialog.askdirectory(title="选择成绩包保存位置")
        if not output_dir:
            return

        folder = self.folder.get().strip()
        pack_name = pack.default_pack_name(self.folder_info.player or "player")
        include_replays = bool(self.include_replays.get())
        scope_text = {"all": "全部", "days30": "最近30天", "days7": "最近7天"}.get(
            self.scope_var.get(), "全部")
        db = self.db

        def work(runner):
            def progress(done, total, note):
                runner._report(done, total, "打包回放 " + note)

            return core.export_scores(
                folder=folder, db=db, scores=chosen_scores,
                output_dir=output_dir, pack_name=pack_name,
                include_replays=include_replays,
                player_name=self.folder_info.player,
                scope="%s（%d 条）" % (scope_text, len(chosen_scores)),
                progress=progress,
                should_cancel=lambda: runner.cancelled.is_set(),
            )

        self._set_busy(True, "正在生成成绩包…")
        self.log("开始导出 %d 条成绩（%s回放）…" % (len(chosen_scores), "含" if include_replays else "不含"))
        self.runner.start(work, on_done=self._on_export_done,
                          on_error=self._on_export_error)

    def _on_export_done(self, result: pack.ExportResult) -> None:
        self._set_busy(False)
        self.progress.configure(value=0)
        self.set_status("成绩包已生成", "#060")
        self.log("导出完成：%s（%d 条成绩 / %d 个谱面 / %d 个回放 / %s）"
                 % (result.path, result.score_count, result.beatmap_count,
                    result.replay_count, pack.pack_size_text(result.size_bytes)))
        if messagebox.askyesno(
            APP_TITLE,
            "成绩包已生成：\n%s\n\n%d 条成绩 · %d 个谱面 · %d 个回放 · %s\n\n"
            "要打开所在文件夹吗？"
            % (result.path, result.score_count, result.beatmap_count,
               result.replay_count, pack.pack_size_text(result.size_bytes)),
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
        messagebox.showerror(APP_TITLE, "导出失败：\n%s" % exc)

    # ------------------------------------------------------------------ #
    # 导入
    # ------------------------------------------------------------------ #
    def _pick_pack(self) -> None:
        chosen = filedialog.askopenfilename(
            title="选择成绩包",
            filetypes=[("成绩包", "*.zip"), ("所有文件", "*.*")],
        )
        if chosen:
            self.pack_path.set(os.path.normpath(chosen))
            self._load_pack()

    def _pick_pack_folder(self) -> None:
        chosen = filedialog.askdirectory(title="选择成绩包文件夹（含 manifest.json）")
        if chosen:
            self.pack_path.set(os.path.normpath(chosen))
            self._load_pack()

    def _load_pack(self) -> None:
        path = self.pack_path.get().strip()
        if not path:
            return
        self.pack_badge.configure(text="读取中…", foreground="#666")
        self.current_plan = None
        self.import_button.configure(state="disabled")

        def work(runner):
            if os.path.isdir(path):
                return pack.load_pack(path), None
            root = pack.extract_pack(path)
            return pack.load_pack(root), root

        self.runner.start(work, on_done=self._on_pack_loaded,
                          on_error=self._on_pack_error)

    def _on_pack_loaded(self, result) -> None:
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
        self.pack_badge.configure(text="✘ " + str(exc), foreground="#a00")
        self.log("成绩包读取失败：%s" % exc)
        messagebox.showerror(APP_TITLE, "成绩包读取失败：\n%s" % exc)

    def _on_conflict_change(self, _event=None) -> None:
        index = self.conflict_combo.current()
        policy = (merge.CONFLICT_KEEP_TARGET, merge.CONFLICT_USE_SOURCE,
                  merge.CONFLICT_SKIP)[max(0, min(index, 2))]
        self.conflict_policy.set(policy)
        self.current_plan = None
        self.import_button.configure(state="disabled")

    def _build_filters(self) -> FilterOptions:
        players = ()
        if self.filter_players.get() and self.folder_info and self.folder_info.player:
            players = (self.folder_info.player,)
        return FilterOptions(players=players)

    def _do_preview(self) -> None:
        if not self._require_folder():
            return
        if self.loaded_pack is None:
            messagebox.showwarning(APP_TITLE, "请先选择成绩包。")
            return

        pack_data = self.loaded_pack
        folder = self.folder.get().strip()
        filters = self._build_filters()
        policy = self.conflict_policy.get()
        beatmaps = self.beatmaps

        def work(runner):
            return core.prepare_import(
                pack=pack_data, folder=folder, filters=filters,
                conflict_policy=policy, beatmaps=beatmaps,
            )

        self._set_busy(True, "正在预演…")
        self.runner.start(work, on_done=self._on_preview_done,
                          on_error=self._on_preview_error)

    def _on_preview_done(self, plan: merge.MergePlan) -> None:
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
            for md5 in plan.missing_beatmaps[:20]:
                lines.append("  ? %s" % md5)
            if len(plan.missing_beatmaps) > 20:
                lines.append("  … 还有 %d 个" % (len(plan.missing_beatmaps) - 20))
            lines.append("")

        self._write_report("\n".join(lines))
        self.log("预演：新增 %d / 重复 %d / 冲突 %d / 过滤 %d"
                 % (plan.new_count, plan.duplicate_count, plan.conflict_count,
                    plan.filtered_count))

        if plan.is_noop:
            self.import_button.configure(state="disabled")
            messagebox.showinfo(APP_TITLE, "目标库已经是这个成绩包的内容，没有需要写入的东西。")
        else:
            self.import_button.configure(state="normal")

    def _on_preview_error(self, exc, detail) -> None:
        self._set_busy(False)
        self.set_status("预演失败", "#a00")
        self.log("预演失败：%s" % exc)
        messagebox.showerror(APP_TITLE, "预演失败：\n%s" % exc)

    def _do_import(self) -> None:
        if not self._require_folder():
            return
        if self.loaded_pack is None or self.current_plan is None:
            messagebox.showwarning(APP_TITLE, "请先点「预演」看一遍结果。")
            return

        info = self.folder_info
        if info is not None and info.process_state == "running":
            messagebox.showerror(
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
            messagebox.showerror(APP_TITLE, outcome.message)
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

        messagebox.showinfo(APP_TITLE, report)

    def _on_import_error(self, exc, detail) -> None:
        self._set_busy(False)
        self.progress.configure(value=0)
        self.set_status("导入失败", "#a00")
        self.log("导入失败：%s" % exc)
        messagebox.showerror(APP_TITLE, "导入失败：\n%s" % exc)

    # ------------------------------------------------------------------ #
    # 备份
    # ------------------------------------------------------------------ #
    def _refresh_backups(self) -> None:
        if not hasattr(self, "backup_tree"):
            return
        for item in self.backup_tree.get_children():
            self.backup_tree.delete(item)
        folder = self.folder.get().strip()
        if not folder or not os.path.isdir(folder):
            return
        for backup in safety.list_backups(folder):
            self.backup_tree.insert(
                "", "end",
                values=(backup.created_text, backup.size_text,
                        backup.md5[:12], os.path.basename(backup.path)),
            )

    def _selected_backup_path(self) -> str | None:
        selection = self.backup_tree.selection()
        if not selection:
            return None
        values = self.backup_tree.item(selection[0], "values")
        if not values:
            return None
        folder = self.folder.get().strip()
        return os.path.join(safety.backup_dir_path(folder), values[3])

    def _do_restore(self) -> None:
        if not self._require_folder():
            return
        path = self._selected_backup_path()
        if not path:
            messagebox.showinfo(APP_TITLE, "请先在列表里选一个备份。")
            return
        if not messagebox.askyesno(
            APP_TITLE,
            "确定要用这个备份覆盖当前的 scores.db 吗？\n\n%s\n\n"
            "（还原前会自动把当前文件再备份一份）" % os.path.basename(path),
        ):
            return

        folder = self.folder.get().strip()

        def work(runner):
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
            messagebox.showerror(APP_TITLE, "还原失败：\n%s" % exc)

        self._set_busy(True, "正在还原…")
        self.runner.start(work, on_done=done, on_error=failed)

    def _open_backup_dir(self) -> None:
        folder = self.folder.get().strip()
        if not folder:
            messagebox.showinfo(APP_TITLE, "请先选择 osu! 文件夹。")
            return
        directory = safety.backup_dir_path(folder)
        if not os.path.isdir(directory):
            messagebox.showinfo(APP_TITLE, "还没有任何备份。")
            return
        self._open_in_explorer(directory)

    # ------------------------------------------------------------------ #
    # 杂项
    # ------------------------------------------------------------------ #
    def _write_report(self, text: str) -> None:
        self.report_text.configure(state="normal")
        self.report_text.delete("1.0", "end")
        self.report_text.insert("1.0", text)
        self.report_text.configure(state="disabled")

    def _show_report(self) -> None:
        self.notebook.select(self.tab_import)

    @staticmethod
    def _open_in_explorer(path: str) -> None:
        try:
            if os.name == "nt":
                os.startfile(path)  # noqa: S606
            else:
                import subprocess
                subprocess.Popen(["xdg-open", path])
        except OSError:
            pass


# --------------------------------------------------------------------------- #
def main() -> int:
    if sys.version_info < (3, 9):
        print("需要 Python 3.9 或更高版本，当前：%s" % sys.version.split()[0])
        return 1

    root = tk.Tk()
    try:
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
    except tk.TclError:
        pass

    app = SyncApp(root)

    def on_close() -> None:
        if app.runner.busy:
            if not messagebox.askyesno(APP_TITLE, "还有任务在跑，确定要退出吗？"):
                return
            app.runner.cancel()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
