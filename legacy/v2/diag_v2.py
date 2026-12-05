# -*- coding: utf-8 -*-
"""scores.db 只读诊断（v2）。

用途：当 osu! 更新导致 scores.db 格式变化、解析失败时，用户可以运行

    python diag_scores_db.py "D:\\Games\\osu!"

把输出整段复制发给开发者。输出里包含：文件头、每条成绩的版本分布、
mods 之后那个字符串的编码分布、online id 情况、是否逐字节 round-trip，
以及解析失败时的「启发式布局扫描」（按 score_version 统计每条成绩的
replay_md5 之后到 ticks 之间的字节数），用于快速定位格式变化点。

本模块只读，不修改任何文件。
"""

from __future__ import annotations

import os
import struct
import sys
from collections import Counter, defaultdict
from typing import Dict, List, Optional, Tuple

from osu_db_v2 import (
    MOD_TARGET_PRACTICE,
    FormatError,
    build_scores_db,
    hex_context,
    parse_scores_db,
    read_db_version,
    ticks_to_datetime,
)
from safety_v2 import scores_db_path

__all__ = ["analyze", "analyze_bytes", "heuristic_layout_scan"]


def _ticks_text(ticks: int) -> str:
    moment = ticks_to_datetime(ticks)
    return moment.strftime("%Y-%m-%d %H:%M:%S UTC") if moment else "超出范围"


def analyze(osu_folder: str) -> str:
    """对 osu! 目录下的 scores.db 做只读诊断，返回多行文本报告。"""
    path = scores_db_path(osu_folder)
    if not os.path.isfile(path):
        return "找不到 scores.db：%s" % path
    with open(path, "rb") as handle:
        raw = handle.read()
    return analyze_bytes(raw, path)


def analyze_bytes(raw: bytes, path: str = "<内存数据>") -> str:
    lines: List[str] = []
    version = struct.unpack_from("<I", raw, 0)[0] if len(raw) >= 4 else None
    lines.append("文件：%s" % path)
    lines.append("大小：%s 字节；scores.db 版本：%s" % (format(len(raw), ","), version))
    lines.append("")

    try:
        db = parse_scores_db(raw)
    except FormatError as exc:
        lines.append("【v2 解析失败】")
        lines.append(str(exc))
        lines.append("")
        lines.append("【启发式布局扫描】（在 replay_md5 之后寻找合理的 ticks，统计中间段长度）")
        try:
            lines.extend(heuristic_layout_scan(raw))
        except Exception as scan_exc:  # noqa: BLE001
            lines.append("  扫描也失败了：%r" % (scan_exc,))
        return "\n".join(lines)

    scores = list(db.all_scores())
    lines.append("【解析成功】谱面组 %d 个，成绩 %d 条" % (db.beatmap_count(), len(scores)))
    rebuilt = build_scores_db(db)
    lines.append("逐字节 round-trip：%s（%d / %d 字节）"
                 % ("一致" if rebuilt == raw else "不一致", len(rebuilt), len(raw)))
    lines.append("")

    players = db.player_counts()
    lines.append("玩家：%s" % "，".join("%s×%d" % kv for kv in sorted(players.items(),
                                                                key=lambda kv: -kv[1])))
    versions = Counter(score.score_version for score in scores)
    lines.append("score_version 分布：%s"
                 % "，".join("%d×%d" % kv for kv in sorted(versions.items())))
    modes = Counter(score.mode for score in scores)
    lines.append("模式分布：%s" % "，".join("%d×%d" % kv for kv in sorted(modes.items())))
    lines.append("mods 之后字符串字段的编码形式：%s" % db.extra_string_forms())
    online = sum(1 for score in scores if score.online_score_id)
    lines.append("带 online score id 的成绩：%d 条" % online)
    tp = sum(1 for score in scores if score.mods & MOD_TARGET_PRACTICE)
    lines.append("Target Practice 成绩：%d 条" % tp)
    if scores:
        lo = min(scores, key=lambda s: s.ticks)
        hi = max(scores, key=lambda s: s.ticks)
        lines.append("游玩时间范围：%s ~ %s" % (_ticks_text(lo.ticks), _ticks_text(hi.ticks)))
    keys = [score.key for score in scores]
    lines.append("(谱面, ticks) 键唯一：%s" % ("是" if len(set(keys)) == len(keys) else "否"))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 启发式扫描：仅用于解析失败时辅助定位
# --------------------------------------------------------------------------- #
_TICK_LO = 630_000_000_000_000_000   # 1999 ~ 2035 之间的 .NET ticks 都落在这个区间
_TICK_HI = 660_000_000_000_000_000


def heuristic_layout_scan(raw: bytes, max_scores: int = 5000) -> List[str]:
    """不依赖固定布局，逐条读出 mode/version/三个字符串，再向后找 ticks。

    输出每个 score_version 对应的「中间段长度」分布。正常情况下中间段
    （6 个计数 + 分数 + 连击 + perfect + mods + 字符串）应为 23~25 字节；
    如果某个版本出现明显不同的长度，就是格式变化的线索。
    """
    pos = 4

    def u8() -> int:
        nonlocal pos
        value = raw[pos]
        pos += 1
        return value

    def i32() -> int:
        nonlocal pos
        value = struct.unpack_from("<i", raw, pos)[0]
        pos += 4
        return value

    def string() -> str:
        nonlocal pos
        marker = u8()
        if marker == 0x00:
            return ""
        if marker != 0x0B:
            raise FormatError("偏移 %d 处字符串标记 0x%02X" % (pos - 1, marker), pos - 1)
        length = 0
        shift = 0
        while True:
            byte = u8()
            length |= (byte & 0x7F) << shift
            if not byte & 0x80:
                break
            shift += 7
        text = raw[pos:pos + length].decode("utf-8", "replace")
        pos += length
        return text

    groups = i32()
    by_version: Dict[int, Counter] = defaultdict(Counter)
    samples: Dict[int, str] = {}
    scanned = 0
    for _group in range(groups):
        string()
        count = i32()
        for _score in range(count):
            if scanned >= max_scores:
                break
            mode = u8()
            version = i32()
            string()
            string()
            string()
            mid_start = pos
            found: Optional[int] = None
            for offset in range(mid_start, min(mid_start + 96, len(raw) - 8)):
                ticks = struct.unpack_from("<q", raw, offset)[0]
                if _TICK_LO < ticks < _TICK_HI:
                    found = offset
                    break
            if found is None:
                by_version[version]["找不到 ticks"] += 1
                break
            middle = found - mid_start
            by_version[version][middle] += 1
            if version not in samples:
                samples[version] = raw[mid_start:found].hex(" ")
            pos = found + 8 + 12
            scanned += 1

    lines = ["  已扫描成绩：%d 条" % scanned]
    for version in sorted(by_version):
        lines.append("  score_version %d：中间段长度分布 %s"
                     % (version, dict(by_version[version])))
        if version in samples:
            lines.append("      样本：%s" % samples[version])
    if pos != len(raw):
        lines.append("  扫描结束位置 %d / 文件长度 %d" % (pos, len(raw)))
    return lines


def main(argv: List[str]) -> int:
    if len(argv) < 2:
        print("用法：python diag_scores_db.py <osu!目录 或 scores.db 路径>")
        return 2
    target = argv[1]
    if os.path.isdir(target):
        report = analyze(target)
    else:
        with open(target, "rb") as handle:
            report = analyze_bytes(handle.read(), target)
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
