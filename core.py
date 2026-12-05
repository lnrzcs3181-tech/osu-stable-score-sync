# -*- coding: utf-8 -*-
"""业务编排层：把各个模块拼成界面能直接调用的几个动作。

界面层（osu_score_sync.py）只调用这里的函数，不直接碰文件，
这样「会写盘的地方」只有一处，便于审查。

对外动作：
    inspect_osu_folder()  读一个 osu! 目录的状态（只读）
    export_scores()       导出成绩包
    prepare_import()      预演融合（只读）
    execute_import()      真正写盘（备份 -> 原子写 -> 复制回放 -> 校验）

v2 相对 v1 的变化：
    * scores.db 解析改用 osu_db（修复 mods 之后字符串字段的读取）；
    * 解析失败时，错误文本里带文件路径 / 大小 / 版本 / 出错位置 / 十六进制上下文，
      界面会弹出「可复制」的对话框，不再需要手抄。

v3 相对 v2 的变化：
    * 导出时把谱面名 + beatmapset 编号写进成绩包（beatmaps.json）；
    * 导入时把「本机缺失的谱面」解析成「曲名 + 难度 + 官网链接」，
      并提供联网反查（针对旧包）与一键复制/导出清单。
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence, Set, Tuple

import safety as safety
from cache import (
    SourceKey, load_osu_path, read_cached_db, read_db_for_display, save_osu_path, save_parsed_cache,
)
from beatmaps import (
    BeatmapIndex,
    BeatmapInfo,
    Md5Cache,
    beatmapset_search_url,
    beatmapset_url,
    mode_name,
    scan_beatmaps,
)
from merge import (
    CONFLICT_KEEP_TARGET,
    FilterOptions,
    MergePlan,
    apply_plan,
    build_plan,
)
from osu_db import Score, ScoresDb, build_scores_db, parse_scores_db, read_scores_db
if TYPE_CHECKING:
    import beatmap_lookup as lookup
    from pack import ExportResult, LoadedPack

__all__ = [
    "OsuFolderInfo",
    "ImportOutcome",
    "MissingBeatmap",
    "inspect_osu_folder",
    "load_osu_path",
    "save_osu_path",
    "save_parsed_cache",
    "build_beatmap_index",
    "export_scores",
    "resolve_missing_beatmaps",
    "lookup_missing_beatmaps",
    "missing_beatmaps_text",
    "missing_beatmaps_csv",
    "prepare_import",
    "execute_import",
    "reload_db",
]


@dataclass
class OsuFolderInfo:
    """一个 osu! 目录的只读体检结果。"""

    folder: str
    ok: bool = False
    error: str = ""            # 完整错误文本（可能多行，界面用可复制对话框展示）
    db: Optional[ScoresDb] = None
    player: str = ""
    build: str = ""
    replay_count: int = 0
    replay_names: Set[str] = field(default_factory=set, repr=False)
    pending_cache_key: Optional[SourceKey] = None
    process_state: str = "unknown"
    writable_issue: str = ""

    @property
    def error_head(self) -> str:
        """错误文本的第一行：给只能显示单行的徽章用。"""
        return self.error.splitlines()[0] if self.error else ""

    @property
    def score_count(self) -> int:
        return self.db.score_count() if self.db is not None else 0

    @property
    def beatmap_count(self) -> int:
        return self.db.beatmap_count() if self.db is not None else 0

    @property
    def process_text(self) -> str:
        return {
            "running": "osu! 正在运行（导入前必须先关闭游戏）",
            "not_running": "osu! 未运行（可以安全写入）",
            "unknown": "无法确认 osu! 是否在运行（为安全起见，导入前请手动确认）",
        }.get(self.process_state, "状态未知")

    @property
    def badge_text(self) -> str:
        if not self.ok:
            return self.error_head or "未识别"
        return "%d 条成绩 · %d 个谱面 · %d 个回放 · 玩家 %s · 构建 %s · db 版本 %s" % (
            self.score_count,
            self.beatmap_count,
            self.replay_count,
            self.player or "未知",
            self.build or "未知",
            self.db.version if self.db is not None else "?",
        )


def inspect_osu_folder(folder: str, load_db: bool = True, cache_path: Optional[str] = None,
                       defer_cache_write: bool = False) -> OsuFolderInfo:
    """只读 osu! 目录；提供工具缓存路径时复用解析结果。进程状态由界面另查。"""
    info = OsuFolderInfo(folder=folder)
    if not folder or not os.path.isdir(folder):
        info.error = "目录不存在：%s" % folder
        return info

    db_path = safety.scores_db_path(folder)
    if not os.path.isfile(db_path):
        info.error = "这个目录里没有 scores.db，不是 osu!stable 的安装目录：%s" % folder
        return info

    info.build = safety.read_osu_build(folder)

    replay_dir = safety.replay_dir_path(folder)
    if os.path.isdir(replay_dir):
        try:
            for name in os.listdir(replay_dir):
                name = name.lower()
                if name.endswith(".osr"):
                    info.replay_names.add(name)
                    info.replay_count += 1
        except OSError:
            info.replay_count = 0

    if load_db:
        try:
            if not cache_path:
                info.db = read_scores_db(db_path)
            elif defer_cache_write:
                info.db, info.pending_cache_key = read_db_for_display(db_path, cache_path)
            else:
                info.db = read_cached_db(db_path, cache_path)
        except Exception as exc:  # noqa: BLE001  解析失败要把完整文本交给界面
            info.error = "scores.db 解析失败：\n%s\nosu! 构建：%s" % (
                exc, info.build or "未知",
            )
            return info
        info.player = info.db.main_player()

    info.ok = True
    return info


def reload_db(folder: str) -> ScoresDb:
    return read_scores_db(safety.scores_db_path(folder))


def build_beatmap_index(folder: str, cache_path: str, progress=None,
                        should_cancel=None) -> BeatmapIndex:
    """扫描 Songs 目录建立 md5 -> 谱面名 的索引（带缓存）。"""
    cache = Md5Cache(cache_path)
    songs_dir = os.path.join(folder, "Songs")
    if not os.path.isdir(songs_dir):
        # 有些用户把 BeatmapDirectory 指到别处，此时只能退化到「没有谱面名」
        return BeatmapIndex()
    return scan_beatmaps(songs_dir, cache=cache, progress=progress,
                         should_cancel=should_cancel)


# --------------------------------------------------------------------------- #
# 导出
# --------------------------------------------------------------------------- #
def export_scores(
    folder: str,
    db: ScoresDb,
    scores: Sequence[Score],
    output_dir: str,
    pack_name: str,
    include_replays: bool,
    player_name: str = "",
    scope: str = "all",
    v1_compat: bool = True,
    beatmaps: Optional[BeatmapIndex] = None,
    progress=None,
    should_cancel=None,
) -> ExportResult:
    """导出成绩包（zip）。v1_compat=True 时用旧版工具也能读的编码写空字符串。

    beatmaps: v3 新增。传入谱面索引后，包里会附带 beatmaps.json，
              记录每个谱面的曲名与 beatmapset 编号，方便对端下载缺失谱面。
    """
    from pack import export_pack

    info = inspect_osu_folder(folder, load_db=False)
    return export_pack(
        db=db,
        scores=scores,
        output_dir=output_dir,
        pack_name=pack_name,
        player_name=player_name or info.player,
        osu_path=folder,
        osu_build=info.build,
        replay_dir=safety.replay_dir_path(folder),
        include_replays=include_replays,
        scope=scope,
        v1_compat=v1_compat,
        beatmap_index=beatmaps,
        progress=progress,
        should_cancel=should_cancel,
    )


# --------------------------------------------------------------------------- #
# 缺失谱面：把 md5 变成人能看懂的东西（v3 核心）
# --------------------------------------------------------------------------- #
@dataclass
class MissingBeatmap:
    """一个本机缺失的谱面，附带可读信息与官网链接。"""

    md5: str
    artist: str = ""
    title: str = ""
    version: str = ""
    creator: str = ""
    mode: int = -1
    beatmap_id: int = 0
    beatmapset_id: int = 0
    score_count: int = 0
    # 信息来源："pack"（成绩包自带）/ "local"（本机 Songs）/ "net"（联网查询）/ "none"
    source: str = "none"

    @property
    def has_name(self) -> bool:
        return bool(self.title or self.artist)

    @property
    def display_name(self) -> str:
        """'Artist - Title [Version]'，缺信息时退回 md5。"""
        if not self.has_name:
            return "（未知谱面）%s" % self.md5
        artist = self.artist or "未知艺术家"
        title = self.title or "未知曲名"
        text = "%s - %s" % (artist, title)
        if self.version:
            text += " [%s]" % self.version
        return text

    @property
    def short_name(self) -> str:
        if not self.has_name:
            return "未知谱面 %s…" % self.md5[:12]
        title = self.title or "未知曲名"
        return "%s [%s]" % (title, self.version) if self.version else title

    @property
    def mode_text(self) -> str:
        return mode_name(self.mode) if self.mode >= 0 else ""

    @property
    def set_url(self) -> str:
        return beatmapset_url(self.beatmapset_id)

    @property
    def best_url(self) -> str:
        """优先给谱面集链接；没有编号时退回官网搜索链接。"""
        if self.set_url:
            return self.set_url
        keyword = " ".join(part for part in (self.artist, self.title) if part)
        return beatmapset_search_url(keyword)

    @property
    def source_text(self) -> str:
        return {
            "pack": "成绩包",
            "local": "本机",
            "net": "联网",
            "none": "未知",
        }.get(self.source, "未知")


def resolve_missing_beatmaps(
    plan: MergePlan,
    pack: Optional[LoadedPack] = None,
    beatmaps: Optional[BeatmapIndex] = None,
    net_cache: Optional["lookup.LookupCache"] = None,
) -> List[MissingBeatmap]:
    """把 plan.missing_beatmaps（一堆 md5）解析成可读的 MissingBeatmap 列表。

    信息来源优先级：
        1. 成绩包自带的 beatmaps.json（v3 导出）
        2. 本机 Songs 扫描结果（说明本机其实有，只是 md5 对不上）
        3. 联网查询缓存（旧包补全）
        4. 都没有 -> 只显示 md5，界面上提供「联网查询」按钮
    结果按「影响成绩数」从多到少排序，方便优先下载。
    """
    result: List[MissingBeatmap] = []
    counts = plan.missing_beatmap_scores or {}

    for md5 in plan.missing_beatmaps:
        item = MissingBeatmap(md5=md5, score_count=counts.get(md5, 0))

        info = None
        if pack is not None:
            raw = pack.beatmap_info_for(md5)
            if raw:
                info = BeatmapInfo.from_pack_dict(md5, raw)
                item.source = "pack"

        if info is None and beatmaps is not None:
            local = beatmaps.get(md5)
            if local is not None:
                info = local
                item.source = "local"

        if info is None and net_cache is not None:
            cached = net_cache.get(md5)
            if cached:
                info = BeatmapInfo.from_pack_dict(md5, cached)
                item.source = "net"

        if info is not None:
            item.artist = info.artist
            item.title = info.title
            item.version = info.version
            item.creator = info.creator
            item.mode = info.mode
            item.beatmap_id = info.beatmap_id
            item.beatmapset_id = info.beatmapset_id

        result.append(item)

    result.sort(key=lambda entry: (-entry.score_count, entry.md5))
    return result


def lookup_missing_beatmaps(
    items: Sequence[MissingBeatmap],
    cache: Optional["lookup.LookupCache"] = None,
    progress=None,
    should_cancel=None,
) -> Dict[str, "lookup.BeatmapLookupResult"]:
    """对「还没有名字」的缺失谱面做联网反查，并回填到 items 上。

    只查缺信息的那些，已经知道名字的不浪费请求。
    """
    todo = [item.md5 for item in items if not item.has_name]
    if not todo:
        return {}

    import beatmap_lookup as lookup

    results = lookup.lookup_many(
        todo, cache=cache, progress=progress, should_cancel=should_cancel
    )

    for item in items:
        found = results.get(item.md5.lower())
        if not found:
            continue
        item.artist = found.artist
        item.title = found.title
        item.version = found.version
        item.creator = found.creator
        item.mode = found.mode
        item.beatmap_id = found.beatmap_id
        item.beatmapset_id = found.beatmapset_id
        item.source = "net"

    return results


def missing_beatmaps_text(items: Sequence[MissingBeatmap]) -> str:
    """人类可读的缺失谱面清单（报告/剪贴板用）。"""
    if not items:
        return "本机没有缺失的谱面。"
    lines = ["本机缺失的谱面（共 %d 个，按影响成绩数排序）：" % len(items), ""]
    for index, item in enumerate(items, start=1):
        lines.append("%2d. %s" % (index, item.display_name))
        detail = []
        if item.mode_text:
            detail.append("模式 %s" % item.mode_text)
        detail.append("影响 %d 条成绩" % item.score_count)
        if item.beatmapset_id:
            detail.append("谱面集 %d" % item.beatmapset_id)
        detail.append("信息来源 %s" % item.source_text)
        lines.append("    " + " · ".join(detail))
        url = item.best_url
        if url:
            lines.append("    %s" % url)
        else:
            lines.append("    md5: %s（无官网信息，可点「联网查询」补全）" % item.md5)
        lines.append("")
    return "\n".join(lines)


def missing_beatmaps_csv(items: Sequence[MissingBeatmap]) -> str:
    """导出成 CSV（Excel 可直接打开）。"""
    header = "序号,曲名,难度,模式,作者,影响成绩数,谱面集ID,谱面ID,md5,链接"
    lines = [header]
    for index, item in enumerate(items, start=1):
        fields = [
            str(index),
            item.title or "",
            item.version or "",
            item.mode_text,
            item.creator or "",
            str(item.score_count),
            str(item.beatmapset_id or ""),
            str(item.beatmap_id or ""),
            item.md5,
            item.best_url,
        ]
        escaped = []
        for field in fields:
            text = str(field).replace('"', '""')
            escaped.append('"%s"' % text if ("," in text or '"' in text) else text)
        lines.append(",".join(escaped))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 导入
# --------------------------------------------------------------------------- #
@dataclass
class ImportOutcome:
    """一次导入执行后的结果。"""

    success: bool
    added: int = 0
    replaced: int = 0
    replays_copied: int = 0
    replays_failed: List[Tuple[str, str]] = field(default_factory=list)
    backup_path: str = ""
    final_total: int = 0
    message: str = ""
    warnings: List[str] = field(default_factory=list)


def prepare_import(
    pack: LoadedPack,
    folder: str,
    filters: Optional[FilterOptions] = None,
    conflict_policy: str = CONFLICT_KEEP_TARGET,
    beatmaps: Optional[BeatmapIndex] = None,
) -> MergePlan:
    """预演：只读目标库 + 计算计划，不写任何文件。"""
    target = reload_db(folder)
    # 「缺失」= 本机 Songs 里没有这个 md5。
    # 必须用整个谱面索引，而不是「目标库里已有成绩的谱面」：
    # 后者会把「装了谱面但还没打过」误判成缺失。
    known = None
    if beatmaps is not None and len(beatmaps) > 0:
        known = beatmaps.md5_set()
    plan = build_plan(
        source=pack.db,
        target=target,
        filters=filters or FilterOptions(),
        conflict_policy=conflict_policy,
        replay_source_dir=pack.replay_dir,
        target_replay_dir=safety.replay_dir_path(folder),
        fill_missing_replays=True,
        known_beatmaps=known,
    )
    return plan


def execute_import(
    pack: LoadedPack,
    folder: str,
    plan: MergePlan,
    progress=None,
    should_cancel=None,
) -> ImportOutcome:
    """真正写盘。顺序：进程检查 -> 重算计划 -> 备份 -> 原子写 -> 校验 -> 复制回放。"""
    outcome = ImportOutcome(success=False)

    # ---- 0. 前置检查（任何一项不过都不写盘） --------------------------- #
    process_state = safety.check_osu_running()
    if process_state == "running":
        outcome.message = "osu! 正在运行，请先完全退出游戏再导入（否则成绩会被游戏覆盖）。"
        return outcome
    if process_state == "unknown":
        outcome.warnings.append(
            "无法确认 osu! 是否在运行，已按「未运行」继续。若导入后成绩没变化，请关闭游戏后重试。"
        )

    db_path = safety.scores_db_path(folder)
    if not os.path.isfile(db_path):
        outcome.message = "找不到 scores.db：%s" % db_path
        return outcome

    write_issue = safety.probe_writable(os.path.dirname(db_path))
    if write_issue:
        outcome.message = write_issue
        return outcome

    if plan.is_noop:
        outcome.success = True
        outcome.message = "没有任何需要写入的内容（成绩已全部存在）。"
        outcome.final_total = plan.target_total
        return outcome

    # ---- 1. 重新读目标库并重算计划，避免预览后目标被改动 --------------- #
    try:
        current_target = reload_db(folder)
    except Exception as exc:  # noqa: BLE001
        outcome.message = "重新读取目标 scores.db 失败：\n%s" % exc
        return outcome

    fresh_plan = build_plan(
        source=pack.db,
        target=current_target,
        filters=_filters_from_plan(plan),
        conflict_policy=plan.conflict_policy,
        replay_source_dir=pack.replay_dir,
        target_replay_dir=safety.replay_dir_path(folder),
        fill_missing_replays=True,
    )
    if fresh_plan.is_noop:
        outcome.success = True
        outcome.message = "目标库已是最新，没有需要写入的内容。"
        outcome.final_total = fresh_plan.target_total
        return outcome

    # ---- 1.5 只补回放、db 不用改的情况：不备份、不重写 scores.db ------- #
    # 此时新增/覆盖都是 0，只有 replay_actions 非空。重写 db 纯属多余，
    # 还会平白产生一份备份并触碰用户文件。
    if fresh_plan.new_count == 0 and fresh_plan.replace_count == 0:
        copied, failed = _copy_replays(
            fresh_plan, folder, progress=progress, should_cancel=should_cancel
        )
        outcome.replays_copied = copied
        outcome.replays_failed = failed
        outcome.final_total = current_target.score_count()
        outcome.success = copied > 0 or not failed
        if copied and not failed:
            outcome.message = "成绩已在目标库中，本次只补充了 %d 个回放文件。" % copied
        elif copied and failed:
            outcome.message = "补充了 %d 个回放，另有 %d 个失败。" % (copied, len(failed))
        else:
            outcome.message = "没有可补充的回放文件。"
            outcome.success = True
        return outcome

    # ---- 2. 备份（失败就中止，原文件一个字节都不动） ------------------- #
    try:
        outcome.backup_path = safety.backup_scores_db(folder)
    except Exception as exc:  # noqa: BLE001
        outcome.message = "备份失败，已中止导入：%s" % exc
        return outcome

    # ---- 3. 计算新内容并序列化 ---------------------------------------- #
    try:
        merge_result = apply_plan(current_target, fresh_plan)
        payload = build_scores_db(merge_result.db)
    except Exception as exc:  # noqa: BLE001
        outcome.message = "生成新的 scores.db 失败，已中止（原文件未改动）：%s" % exc
        return outcome

    # ---- 4. 写盘前自检：能不能被解析回来 ------------------------------ #
    try:
        check = parse_scores_db(payload)
    except Exception as exc:  # noqa: BLE001
        outcome.message = "新数据自检失败，已中止（原文件未改动）：\n%s" % exc
        return outcome

    # 冲突覆盖是原地替换，条数不变；只有新增会让总数增加。
    expected_total = current_target.score_count() + merge_result.added
    if check.score_count() != expected_total:
        outcome.message = (
            "自检条数不符（期望 %d，实际 %d），已中止（原文件未改动）。"
            % (expected_total, check.score_count())
        )
        return outcome

    # ---- 5. 原子写入 --------------------------------------------------- #
    try:
        safety.atomic_write_bytes(db_path, payload)
    except Exception as exc:  # noqa: BLE001
        outcome.message = "写入 scores.db 失败：%s\n备份文件：%s" % (exc, outcome.backup_path)
        return outcome

    # ---- 6. 写后校验 --------------------------------------------------- #
    try:
        verify = reload_db(folder)
    except Exception as exc:  # noqa: BLE001
        outcome.message = (
            "写入后无法读回 scores.db：\n%s\n请用备份还原：%s" % (exc, outcome.backup_path)
        )
        return outcome

    if verify.score_count() != expected_total:
        outcome.message = (
            "写入后校验失败（期望 %d 条，实际 %d 条）。请用备份还原：%s"
            % (expected_total, verify.score_count(), outcome.backup_path)
        )
        return outcome

    outcome.added = merge_result.added
    outcome.replaced = merge_result.replaced
    outcome.final_total = verify.score_count()

    # ---- 7. 复制回放（失败只记录，不影响成绩已写入的事实） ------------- #
    if fresh_plan.replay_actions:
        outcome.replays_copied, outcome.replays_failed = _copy_replays(
            fresh_plan, folder, progress=progress, should_cancel=should_cancel
        )

    outcome.success = True
    outcome.message = "导入完成。"
    return outcome


def _filters_from_plan(plan: MergePlan) -> FilterOptions:
    """从计划里取回原始过滤条件。

    必须取回真实条件：若退化成「不过滤」，会把用户排除掉的成绩也写进去。
    """
    if isinstance(plan.filters, FilterOptions):
        return plan.filters
    return FilterOptions()


def _copy_replays(
    plan: MergePlan,
    folder: str,
    progress=None,
    should_cancel=None,
) -> Tuple[int, List[Tuple[str, str]]]:
    target_dir = safety.replay_dir_path(folder)
    os.makedirs(target_dir, exist_ok=True)

    copied = 0
    failed: List[Tuple[str, str]] = []
    total = len(plan.replay_actions)

    for index, action in enumerate(plan.replay_actions, start=1):
        if should_cancel is not None and should_cancel():
            break
        destination = os.path.join(target_dir, action.target_name)
        try:
            if os.path.exists(destination):
                # 双保险：目标已存在就换个名字，绝不覆盖用户已有回放
                stem, ext = os.path.splitext(action.target_name)
                counter = 1
                while os.path.exists(destination):
                    destination = os.path.join(
                        target_dir, "%s_sync%d%s" % (stem, counter, ext)
                    )
                    counter += 1
            shutil.copy2(action.source_path, destination)
            copied += 1
        except OSError as exc:
            failed.append((action.target_name, str(exc)))
        if progress is not None and (index % 20 == 0 or index == total):
            progress(index, total, action.target_name)

    return copied, failed
