# -*- coding: utf-8 -*-
"""融合引擎：把「源成绩集」并进「目标成绩集」。

刻意写成纯函数 + 显式数据对象，不碰文件系统（只读回放目录列文件名），
方便单元测试，也方便人工/其它 AI 审查逻辑是否正确。

核心身份键：(beatmap_md5, ticks)
    实测依据：目标库 1025 条、回放 1197 条，该键在两边都全局唯一。
    因此「同一份包反复导入」天然幂等，不需要任何「谁更新」的判定。

融合规则：
    1. 源里被用户过滤条件排除的 -> FILTERED，不参与后续；
    2. 键不在目标里            -> NEW，插入对应谱面组；
    3. 键在目标里且语义字段一致 -> DUP，跳过（不重复写）；
    4. 键在目标里但字段不一致   -> CONFLICT，按策略处理（默认保留目标）；
    5. 组内按 total_score 降序稳定排序（与 osu! 自身写法一致）；
       目标原有的组顺序不变，新谱面组按源顺序追加到末尾。
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from osu_db import Score, ScoresDb

__all__ = [
    "FilterOptions",
    "ReplayAction",
    "MergePlan",
    "MergeResult",
    "build_plan",
    "apply_plan",
    "summarize_plan",
    "CONFLICT_KEEP_TARGET",
    "CONFLICT_USE_SOURCE",
    "CONFLICT_SKIP",
]

# 冲突处理策略
CONFLICT_KEEP_TARGET = "keep_target"   # 保留目标机已有成绩（默认，最安全）
CONFLICT_USE_SOURCE = "use_source"     # 用包里的覆盖
CONFLICT_SKIP = "skip"                 # 只报告，两边都不动

_CONFLICT_POLICIES = (CONFLICT_KEEP_TARGET, CONFLICT_USE_SOURCE, CONFLICT_SKIP)


@dataclass
class FilterOptions:
    """导入时的过滤条件。默认全放开（用户要求：默认不按玩家名过滤）。"""

    players: Tuple[str, ...] = ()          # 空 = 不过滤玩家
    modes: Tuple[int, ...] = ()            # 空 = 不过滤模式
    ticks_from: Optional[int] = None       # 含
    ticks_to: Optional[int] = None         # 含

    def allows(self, score: Score) -> bool:
        if self.players and score.player not in self.players:
            return False
        if self.modes and score.mode not in self.modes:
            return False
        if self.ticks_from is not None and score.ticks < self.ticks_from:
            return False
        if self.ticks_to is not None and score.ticks > self.ticks_to:
            return False
        return True

    def describe(self) -> str:
        parts = [
            "玩家=%s" % ("全部" if not self.players else "/".join(self.players)),
            "模式=%s" % ("全部" if not self.modes else "/".join(str(m) for m in self.modes)),
        ]
        if self.ticks_from is None and self.ticks_to is None:
            parts.append("时间=全部")
        else:
            parts.append("时间=已限定")
        return "，".join(parts)


@dataclass
class ReplayAction:
    """一个回放文件的搬运计划。"""

    source_path: str
    target_name: str
    score_key: Tuple[str, int]
    reason: str          # "new_score" / "fill_missing" / "renamed"
    note: str = ""


@dataclass
class MergePlan:
    """预演结果：只描述「将要做什么」，不产生任何副作用。"""

    new_scores: List[Score] = field(default_factory=list)
    duplicate_count: int = 0
    filtered_count: int = 0
    conflicts: List[Tuple[Score, Score]] = field(default_factory=list)  # (源, 目标)

    replay_actions: List[ReplayAction] = field(default_factory=list)
    replay_skipped_same: int = 0
    replay_missing: int = 0            # 该有回放，但包里没有
    replay_ignored_no_dir: int = 0     # 包里根本没有 replays 目录（轻量包）

    missing_beatmaps: List[str] = field(default_factory=list)
    # v3：{md5: 该谱面上有多少条成绩会被写入}，用于让用户按影响面优先下载谱面
    missing_beatmap_scores: Dict[str, int] = field(default_factory=dict)

    source_total: int = 0
    target_total: int = 0
    conflict_policy: str = CONFLICT_KEEP_TARGET
    filter_text: str = ""
    filters: Optional["FilterOptions"] = None   # 原始过滤条件，执行阶段重算时复用

    @property
    def new_count(self) -> int:
        return len(self.new_scores)

    @property
    def conflict_count(self) -> int:
        return len(self.conflicts)

    @property
    def replace_count(self) -> int:
        """实际会被覆盖的冲突条数。"""
        return self.conflict_count if self.conflict_policy == CONFLICT_USE_SOURCE else 0

    @property
    def final_total(self) -> int:
        # 冲突覆盖是「就地替换」，条数不变；只有新增会让总数变大。
        return self.target_total + self.new_count

    @property
    def is_noop(self) -> bool:
        """没有任何实际改动（重复导入时应为 True）。"""
        return (
            self.new_count == 0
            and self.replace_count == 0
            and not self.replay_actions
        )


@dataclass
class MergeResult:
    """执行结果（写入后）。"""

    db: ScoresDb
    added: int
    replaced: int


# --------------------------------------------------------------------------- #
# 预演
# --------------------------------------------------------------------------- #
def build_plan(
    source: ScoresDb,
    target: ScoresDb,
    filters: Optional[FilterOptions] = None,
    conflict_policy: str = CONFLICT_KEEP_TARGET,
    replay_source_dir: Optional[str] = None,
    target_replay_dir: Optional[str] = None,
    fill_missing_replays: bool = True,
    known_beatmaps: Optional[Set[str]] = None,
) -> MergePlan:
    """计算融合计划（无副作用）。

    replay_source_dir: 成绩包里 replays/ 目录；None 或空目录表示包里没有回放
    target_replay_dir: 目标 osu! 的 Data\\r 目录，用于判断回放是否已存在
    known_beatmaps:    目标端已知的谱面 md5 集合；给了才会统计「缺谱面」
    """
    if conflict_policy not in _CONFLICT_POLICIES:
        raise ValueError("未知的冲突策略：%r" % (conflict_policy,))

    filters = filters or FilterOptions()
    plan = MergePlan(
        conflict_policy=conflict_policy,
        filter_text=filters.describe(),
        filters=filters,
        source_total=source.score_count(),
        target_total=target.score_count(),
    )

    target_index: Dict[Tuple[str, int], Score] = target.key_index()
    planned_keys: Set[Tuple[str, int]] = set()
    duplicate_scores: List[Score] = []   # 用于「目标已有成绩但缺回放」时补文件

    for score in source.all_scores():
        if not filters.allows(score):
            plan.filtered_count += 1
            continue

        key = score.key
        if key in planned_keys:          # 源包自身重复，兜一层
            plan.duplicate_count += 1
            continue
        planned_keys.add(key)

        existing = target_index.get(key)
        if existing is None:
            plan.new_scores.append(score)
        elif existing.identity == score.identity:
            plan.duplicate_count += 1
            duplicate_scores.append(score)
        else:
            plan.conflicts.append((score, existing))

    # ---- 会真正写入目标库的成绩 ---------------------------------------- #
    to_write: List[Score] = list(plan.new_scores)
    if conflict_policy == CONFLICT_USE_SOURCE:
        to_write.extend(src for src, _dst in plan.conflicts)

    # ---- 缺谱面统计 ---------------------------------------------------- #
    # v3：除了 md5 列表，还统计「每个缺失谱面影响多少条成绩」，
    # 这样用户可以优先下载最值钱的那几张谱面。
    if known_beatmaps is not None and to_write:
        missing_counts: Dict[str, int] = {}
        for score in to_write:
            if score.beatmap_md5 not in known_beatmaps:
                missing_counts[score.beatmap_md5] = missing_counts.get(score.beatmap_md5, 0) + 1
        plan.missing_beatmap_scores = missing_counts
        plan.missing_beatmaps = sorted(
            missing_counts, key=lambda md5: (-missing_counts[md5], md5)
        )

    # ---- 回放计划 ------------------------------------------------------ #
    _plan_replays(
        plan=plan,
        to_write=to_write,
        duplicate_scores=duplicate_scores if fill_missing_replays else [],
        replay_source_dir=replay_source_dir,
        target_replay_dir=target_replay_dir,
    )

    return plan


def _list_replays(replay_dir: Optional[str]) -> Dict[str, str]:
    """返回 {文件名小写: 完整路径}。"""
    if not replay_dir or not os.path.isdir(replay_dir):
        return {}
    found: Dict[str, str] = {}
    try:
        names = os.listdir(replay_dir)
    except OSError:
        return {}
    for name in names:
        if name.lower().endswith(".osr"):
            found[name.lower()] = os.path.join(replay_dir, name)
    return found


def _target_replay_names(target_replay_dir: Optional[str]) -> Set[str]:
    if not target_replay_dir or not os.path.isdir(target_replay_dir):
        return set()
    try:
        return {
            name.lower()
            for name in os.listdir(target_replay_dir)
            if name.lower().endswith(".osr")
        }
    except OSError:
        return set()


def _same_file_content(path_a: str, path_b: str) -> bool:
    """比较两个文件内容是否一致（先比大小，再比 md5）。"""
    try:
        if os.path.getsize(path_a) != os.path.getsize(path_b):
            return False
        digest_a = _md5(path_a)
        digest_b = _md5(path_b)
    except OSError:
        return False
    return bool(digest_a) and digest_a == digest_b


def _md5(path: str) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _plan_replays(
    plan: MergePlan,
    to_write: Sequence[Score],
    duplicate_scores: Sequence[Score],
    replay_source_dir: Optional[str],
    target_replay_dir: Optional[str],
) -> None:
    source_files = _list_replays(replay_source_dir)
    if not source_files:
        plan.replay_ignored_no_dir = len(to_write) + len(duplicate_scores)
        return

    target_names = _target_replay_names(target_replay_dir)
    planned_names: Set[str] = set()

    # 目标目录里已有文件的 md5 缓存（按需计算，避免整目录预先哈希）
    target_md5_cache: Dict[str, str] = {}

    def target_md5(name: str) -> str:
        lowered = name.lower()
        if lowered not in target_md5_cache:
            try:
                target_md5_cache[lowered] = _md5(os.path.join(target_replay_dir or "", name))
            except OSError:
                target_md5_cache[lowered] = ""
        return target_md5_cache[lowered]

    def already_have_same_content(source_path: str, source_md5: str, size: int) -> bool:
        """目标目录里是否已经存在一个内容完全相同的回放（不管叫什么名字）。

        这一层是必需的：回放发生改名冲突后，第二次导入如果只看「规范名」，
        会一路 _sync2、_sync3 无限增生。按内容判重才能真正幂等。
        """
        for existing in sorted(target_names):
            full = os.path.join(target_replay_dir or "", existing)
            try:
                if os.path.getsize(full) != size:
                    continue
            except OSError:
                continue
            if target_md5(existing) == source_md5:
                return True
        return False

    def queue(score: Score, reason: str) -> None:
        name = score.replay_filename
        lowered = name.lower()
        if lowered in planned_names:
            return
        source_path = source_files.get(lowered)
        if source_path is None:
            plan.replay_missing += 1
            return

        try:
            source_size = os.path.getsize(source_path)
        except OSError:
            plan.replay_missing += 1
            return

        if lowered in target_names:
            existing_path = os.path.join(target_replay_dir or "", name)
            if _same_file_content(source_path, existing_path):
                plan.replay_skipped_same += 1
                return

            # 规范名被占用且内容不同。先看目标里是否已有「同内容、别的名字」的副本，
            # 有就说明之前已经补过，直接跳过（保证反复导入幂等）。
            try:
                source_md5 = _md5(source_path)
            except OSError:
                plan.replay_missing += 1
                return
            if already_have_same_content(source_path, source_md5, source_size):
                plan.replay_skipped_same += 1
                return

            # 确实没有：另存新名，绝不覆盖用户已有文件
            stem, ext = os.path.splitext(name)
            index = 1
            while True:
                candidate = "%s_sync%d%s" % (stem, index, ext)
                if (candidate.lower() not in target_names
                        and candidate.lower() not in planned_names):
                    break
                index += 1
            planned_names.add(candidate.lower())
            plan.replay_actions.append(
                ReplayAction(
                    source_path=source_path,
                    target_name=candidate,
                    score_key=score.key,
                    reason="renamed",
                    note="目标已有同名但内容不同的回放，已另存为新文件名",
                )
            )
            return

        planned_names.add(lowered)
        plan.replay_actions.append(
            ReplayAction(
                source_path=source_path,
                target_name=name,
                score_key=score.key,
                reason=reason,
            )
        )

    for score in to_write:
        queue(score, "new_score")

    # 成绩已在目标库里、但目标缺回放文件 -> 只补文件，不动 db
    for score in duplicate_scores:
        queue(score, "fill_missing")


# --------------------------------------------------------------------------- #
# 执行
# --------------------------------------------------------------------------- #
def apply_plan(target: ScoresDb, plan: MergePlan) -> MergeResult:
    """把计划套用到目标库，返回新的 ScoresDb（不修改传入对象）。"""
    groups: List[List] = [
        [beatmap_md5, list(scores)] for beatmap_md5, scores in target.groups
    ]
    group_index: Dict[str, int] = {
        beatmap_md5: index for index, (beatmap_md5, _s) in enumerate(groups)
    }

    added = 0
    for score in plan.new_scores:
        position = group_index.get(score.beatmap_md5)
        if position is None:
            groups.append([score.beatmap_md5, [score]])
            group_index[score.beatmap_md5] = len(groups) - 1
        else:
            groups[position][1].append(score)
        added += 1

    replaced = 0
    if plan.conflict_policy == CONFLICT_USE_SOURCE and plan.conflicts:
        location: Dict[Tuple[str, int], Tuple[int, int]] = {}
        for index, (_beatmap, scores) in enumerate(groups):
            for offset, score in enumerate(scores):
                location[score.key] = (index, offset)
        for source_score, _target_score in plan.conflicts:
            found = location.get(source_score.key)
            if found is None:
                continue
            index, offset = found
            groups[index][1][offset] = source_score
            replaced += 1

    # 组内按分数降序稳定排序（与 osu! 自身一致）
    for _beatmap, scores in groups:
        if len(scores) > 1:
            scores.sort(key=lambda item: item.total_score, reverse=True)

    result_db = ScoresDb(
        version=target.version,
        groups=[(beatmap_md5, scores) for beatmap_md5, scores in groups],
    )
    return MergeResult(db=result_db, added=added, replaced=replaced)


def summarize_plan(plan: MergePlan) -> str:
    """给日志/报告用的多行摘要。"""
    lines = [
        "源成绩：%d 条；目标现有：%d 条" % (plan.source_total, plan.target_total),
        "新增：%d 条    完全重复（跳过）：%d 条    冲突：%d 条    被过滤：%d 条"
        % (plan.new_count, plan.duplicate_count, plan.conflict_count, plan.filtered_count),
        "回放：待复制 %d 个，内容相同跳过 %d 个，包内缺失 %d 个"
        % (len(plan.replay_actions), plan.replay_skipped_same, plan.replay_missing),
        "融合后目标成绩总数：%d 条" % plan.final_total,
        "过滤条件：%s；冲突策略：%s" % (plan.filter_text, plan.conflict_policy),
    ]
    if plan.replay_ignored_no_dir:
        lines.append("本次成绩包不含回放，只同步排行榜成绩。")
    if plan.missing_beatmaps:
        lines.append(
            "提示：有 %d 个谱面在本机不存在，对应成绩会写入，但游戏里要等谱面导入后才看得到。"
            % len(plan.missing_beatmaps)
        )
    return "\n".join(lines)
