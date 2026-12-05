# -*- coding: utf-8 -*-
"""osu!stable scores.db 读写（v2）。

本模块只负责「二进制 <-> Python 对象」的转换，不含任何业务判断，
方便单独测试，也方便其它 AI 审查。

文件格式（依据：ppy/osu 官方 wiki「Legacy database file structure」，
并在本机真实数据上逐字节 round-trip 验证通过）：

    u32  version                      # 例如 20260924
    i32  group_count
    重复 group_count 次:
        string  beatmap_md5           # 组键，32 位小写十六进制
        i32     score_count
        重复 score_count 次:
            u8      mode              # 0=std 1=taiko 2=ctb 3=mania
            i32     score_version     # 打出这条成绩时的 osu! 版本日期，例如 20260412
            string  beatmap_md5
            string  player
            string  replay_md5
            u16 x6  count_300, count_100, count_50, count_geki, count_katu, count_miss
            i32     total_score
            u16     max_combo
            u8      perfect
            i32     mods
            string  extra_string      # 官方文档："Should always be empty"
            i64     ticks             # .NET UTC ticks（0001-01-01 起算）
            i32     -1                # 官方文档："Should always be 0xffffffff"
            i64     online_score_id   # 官方文档："Online Score ID"，未提交的本地成绩通常为 0
            f64     tp_extra          # 仅当 mods 含 Target Practice（bit 23）时才存在

    string = 0x00（"不存在"）或 0x0B + ULEB128(字节长度) + UTF-8 字节

v1 -> v2 修复了什么：
    v1 把 mods 之后的那个字符串当成固定 1 字节的 u8（名叫 extra_byte）。
    这只有在它恰好被 osu! 写成 0x00 时才碰巧正确（v1 作者那台机器就是这样）。
    本机 scores.db（版本 20260924）里，旧版本打出的成绩把这个字段写成 0x0B 0x00（两字节），
    于是第二条成绩起整体错位 2 字节，最终在偏移 176 处读到 0x01 当作字符串标记而报错：
        偏移 176 处字符串标记异常：0x01（期望 0x00 或 0x0B）
    v2 按官方定义把它当字符串读取，并记录每个字符串的「原始编码」，写回时逐字节还原。

设计原则：
    * 每个字符串都记住原始编码（0x00 / 0x0B+长度），写回时原样还原，保证 round-trip 字节一致；
    * tail（-1 + online_score_id）/ tp_extra 等不透明字段原样搬运，绝不猜测、绝不重建；
    * 读取时严格校验结构，结构不符就抛 FormatError，并附带组号 / 条号 / 偏移 / 十六进制上下文，
      方便用户直接把报错复制出来排查。宁可不写也不写坏。
"""

from __future__ import annotations

import datetime as _dt
import struct
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

__all__ = [
    "FILETIME_EPOCH_TICKS",
    "FormatError",
    "Score",
    "ScoresDb",
    "parse_scores_db",
    "build_scores_db",
    "read_scores_db",
    "read_db_version",
    "ticks_to_datetime",
    "datetime_to_ticks",
    "replay_filename_for",
    "MOD_BITS",
    "MOD_TARGET_PRACTICE",
    "mods_text",
    "hex_context",
]

# Windows FILETIME 纪元(1601-01-01) 与 .NET ticks 纪元(0001-01-01) 的差值。
# 回放文件名中的时间戳 = ticks - 本常量（v1 实测 1197/1197 个文件吻合）。
FILETIME_EPOCH_TICKS = 504_911_232_000_000_000

TAIL_SIZE = 12          # i32(-1) + i64(online_score_id)
TP_EXTRA_SIZE = 8       # Target Practice 模组才有的 double
MARKER_EMPTY = 0x00
MARKER_STRING = 0x0B
MAX_STRING_BYTES = 1 << 20

# 单条成绩里 u16 计数字段的顺序，解析/写回都用它，避免手写 6 个字段顺序出错
COUNT_FIELDS = (
    "count_300",
    "count_100",
    "count_50",
    "count_geki",
    "count_katu",
    "count_miss",
)

# Score 里所有「字符串字段」的名字；写回时逐个查 raw_strings 决定编码
STRING_FIELDS = ("beatmap_md5", "player", "replay_md5", "extra_string")

# mods 位标记（osu!stable 定义，与 lazer 的 LegacyMods 一致）
MOD_BITS: Tuple[Tuple[int, str], ...] = (
    (1 << 0, "NF"),
    (1 << 1, "EZ"),
    (1 << 2, "TD"),
    (1 << 3, "HD"),
    (1 << 4, "HR"),
    (1 << 5, "SD"),
    (1 << 6, "DT"),
    (1 << 7, "RX"),
    (1 << 8, "HT"),
    (1 << 9, "NC"),
    (1 << 10, "FL"),
    (1 << 11, "AT"),
    (1 << 12, "SO"),
    (1 << 13, "AP"),
    (1 << 14, "PF"),
    (1 << 15, "4K"),
    (1 << 16, "5K"),
    (1 << 17, "6K"),
    (1 << 18, "7K"),
    (1 << 19, "8K"),
    (1 << 20, "FI"),
    (1 << 21, "RN"),
    (1 << 22, "CN"),
    (1 << 23, "TP"),
    (1 << 24, "9K"),
    (1 << 25, "CO"),
    (1 << 26, "1K"),
    (1 << 27, "3K"),
    (1 << 28, "2K"),
    (1 << 29, "V2"),
    (1 << 30, "MR"),
)
MOD_TARGET_PRACTICE = 1 << 23   # 该模组存在时，成绩末尾多出一个 double


class FormatError(Exception):
    """scores.db 结构与预期不符（多半是 osu! 版本差异）。

    offset: 出错位置（文件字节偏移），供上层生成十六进制上下文；None 表示无法定位。
    """

    def __init__(self, message: str, offset: Optional[int] = None) -> None:
        super().__init__(message)
        self.offset = offset


# --------------------------------------------------------------------------- #
# 报错辅助：十六进制上下文
# --------------------------------------------------------------------------- #
def hex_context(buf: bytes, offset: int, before: int = 16, after: int = 32,
                per_line: int = 16) -> str:
    """把出错位置附近的字节排成 hexdump，标记出错的那一行。

    这是 v2 新增的：用户把报错复制出来时，开发者不用再猜「偏移 176 处」到底是什么字节。
    """
    if offset is None or offset < 0:
        offset = 0
    offset = min(offset, max(0, len(buf) - 1))
    start = max(0, (offset - before) // per_line * per_line)
    end = min(len(buf), offset + after)
    lines: List[str] = []
    pos = start
    while pos < end:
        chunk = buf[pos:pos + per_line]
        hexs = " ".join("%02X" % byte for byte in chunk)
        asc = "".join(chr(byte) if 32 <= byte < 127 else "." for byte in chunk)
        marker = "   <-- 出错位置 0x%X" % offset if pos <= offset < pos + per_line else ""
        lines.append("  %08X  %-47s  |%s|%s" % (pos, hexs, asc, marker))
        pos += per_line
    if not lines:
        return "  （文件为空）"
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 字符串编码 / 解码（0x00 与 0x0B 两种形式都要认，并且要能原样写回）
# --------------------------------------------------------------------------- #
def encode_string(text: str, null_form: bool = False) -> bytes:
    """按 osu! 的规则编码一个字符串。

    null_form=True 时写 0x00（"字段不存在"），否则写 0x0B + ULEB128(长度) + UTF-8。
    两种形式 osu! 都能读；对空字符串而言两种形式在真实文件里都出现过。
    """
    if null_form:
        return bytes([MARKER_EMPTY])
    payload = text.encode("utf-8")
    out = bytearray([MARKER_STRING])
    value = len(payload)
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out) + payload


def decode_string(raw: bytes) -> Optional[str]:
    """尝试把一段字节当作 osu! 字符串解码；不是合法编码时返回 None。"""
    if not raw:
        return None
    if raw[0] == MARKER_EMPTY:
        return "" if len(raw) == 1 else None
    if raw[0] != MARKER_STRING:
        return None
    length = 0
    shift = 0
    pos = 1
    while True:
        if pos >= len(raw):
            return None
        byte = raw[pos]
        pos += 1
        length |= (byte & 0x7F) << shift
        if not byte & 0x80:
            break
        shift += 7
        if shift > 63:
            return None
    if len(raw) - pos != length:
        return None
    return raw[pos:].decode("utf-8", "replace")


# --------------------------------------------------------------------------- #
# 底层二进制读写
# --------------------------------------------------------------------------- #
class _Reader:
    __slots__ = ("buf", "pos")

    def __init__(self, buf: bytes) -> None:
        self.buf = buf
        self.pos = 0

    def _need(self, n: int) -> None:
        if self.pos + n > len(self.buf):
            raise FormatError(
                "偏移 %d（0x%X）处文件提前结束：还需要 %d 字节，但文件总共只有 %d 字节"
                % (self.pos, self.pos, n, len(self.buf)),
                offset=self.pos,
            )

    def u8(self) -> int:
        self._need(1)
        value = self.buf[self.pos]
        self.pos += 1
        return value

    def u16(self) -> int:
        self._need(2)
        value = struct.unpack_from("<H", self.buf, self.pos)[0]
        self.pos += 2
        return value

    def u32(self) -> int:
        self._need(4)
        value = struct.unpack_from("<I", self.buf, self.pos)[0]
        self.pos += 4
        return value

    def i32(self) -> int:
        self._need(4)
        value = struct.unpack_from("<i", self.buf, self.pos)[0]
        self.pos += 4
        return value

    def i64(self) -> int:
        self._need(8)
        value = struct.unpack_from("<q", self.buf, self.pos)[0]
        self.pos += 8
        return value

    def take(self, n: int) -> bytes:
        self._need(n)
        value = self.buf[self.pos:self.pos + n]
        self.pos += n
        return value

    def uleb(self) -> int:
        result = 0
        shift = 0
        while True:
            byte = self.u8()
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7
            if shift > 63:
                raise FormatError(
                    "偏移 %d（0x%X）处 ULEB128 长度字段异常（超过 63 位）" % (self.pos, self.pos),
                    offset=self.pos,
                )

    def string(self) -> Tuple[str, bytes]:
        """读一个 osu! 字符串，返回 (文本, 原始编码字节)。

        原始编码会被 Score 记住，写回时原样还原（而不是统一改成某一种形式）。
        """
        start = self.pos
        marker = self.u8()
        if marker == MARKER_EMPTY:
            return "", self.buf[start:start + 1]
        if marker != MARKER_STRING:
            raise FormatError(
                "偏移 %d（0x%X）处字符串标记异常：0x%02X（期望 0x00 或 0x0B）"
                % (start, start, marker),
                offset=start,
            )
        length = self.uleb()
        if length > MAX_STRING_BYTES:
            raise FormatError(
                "偏移 %d（0x%X）处字符串长度异常：%d（上限 %d）"
                % (start, start, length, MAX_STRING_BYTES),
                offset=start,
            )
        payload = self.take(length)
        return payload.decode("utf-8", "replace"), self.buf[start:self.pos]


class _Writer:
    __slots__ = ("buf",)

    def __init__(self) -> None:
        self.buf = bytearray()

    def u8(self, value: int) -> None:
        _check_range("u8", value, 0, 0xFF)
        self.buf.append(value)

    def u16(self, value: int) -> None:
        _check_range("u16", value, 0, 0xFFFF)
        self.buf += struct.pack("<H", value)

    def u32(self, value: int) -> None:
        _check_range("u32", value, 0, 0xFFFFFFFF)
        self.buf += struct.pack("<I", value)

    def i32(self, value: int) -> None:
        _check_range("i32", value, -0x80000000, 0x7FFFFFFF)
        self.buf += struct.pack("<i", value)

    def i64(self, value: int) -> None:
        _check_range("i64", value, -0x8000000000000000, 0x7FFFFFFFFFFFFFFF)
        self.buf += struct.pack("<q", value)

    def raw(self, data: bytes) -> None:
        self.buf += data

    def string(self, text: str) -> None:
        """没有原始编码可用时的默认写法：0x0B + 长度（与 v1 及 osu! 写非空字符串的方式一致）。"""
        self.buf += encode_string(text)


def _check_range(name: str, value: int, low: int, high: int) -> None:
    if not isinstance(value, int):
        raise TypeError("%s 必须是整数，收到 %r" % (name, type(value)))
    if not low <= value <= high:
        raise ValueError("%s 超出范围：%d 不在 [%d, %d]" % (name, value, low, high))


# --------------------------------------------------------------------------- #
# 数据对象
# --------------------------------------------------------------------------- #
@dataclass
class Score:
    """一条本地成绩记录（scores.db 内的一条）。"""

    mode: int
    score_version: int
    beatmap_md5: str
    player: str
    replay_md5: str
    count_300: int
    count_100: int
    count_50: int
    count_geki: int
    count_katu: int
    count_miss: int
    total_score: int
    max_combo: int
    perfect: int
    mods: int
    extra_string: str = ""              # 官方："Should always be empty"；这里只负责原样搬运
    ticks: int = 0
    tail: bytes = b"\xff\xff\xff\xff" + b"\x00" * 8   # i32(-1) + i64(online_score_id)
    tp_extra: bytes = b""               # 仅 Target Practice 模组：8 字节 double
    # 每个字符串字段在文件里的原始编码；写回时优先用它，保证逐字节一致
    raw_strings: Dict[str, bytes] = field(default_factory=dict, repr=False, compare=False)

    # ---- 身份 ---------------------------------------------------------- #
    @property
    def key(self) -> Tuple[str, int]:
        """跨机器唯一的身份键：(谱面 md5, 游玩时刻 ticks)。

        v1 实测：目标库 1025 条、回放 1197 条，(谱面, ticks) 全部唯一，
        因此用它可以做到「同一份成绩包反复导入天然幂等」。
        """
        return (self.beatmap_md5, self.ticks)

    @property
    def identity(self) -> Tuple:
        """判断「是不是同一次游玩」的语义字段。

        刻意排除 replay_md5 与 score_version：
        replay_md5 在 db 与 .osr 之间本来就不一致（v1 实测 782/1025），
        不同机器导出的副本也可能不同，不应据此判定为冲突。
        """
        return (
            self.mode,
            self.player,
            self.count_300,
            self.count_100,
            self.count_50,
            self.count_geki,
            self.count_katu,
            self.count_miss,
            self.total_score,
            self.max_combo,
            self.perfect,
            self.mods,
        )

    # ---- 不透明字段的只读视图 ------------------------------------------ #
    @property
    def online_score_id(self) -> int:
        """tail 后 8 字节按官方定义是 Online Score ID；tail 长度不对时返回 0。"""
        if len(self.tail) != TAIL_SIZE:
            return 0
        return struct.unpack_from("<q", self.tail, 4)[0]

    @property
    def extra_string_form(self) -> str:
        """extra_string 在文件里的编码形式：'00' / '0b00' / 'text' / 'default'。"""
        raw = self.raw_strings.get("extra_string")
        if raw is None:
            return "default"
        if raw == b"\x00":
            return "00"
        if raw == b"\x0b\x00":
            return "0b00"
        return "text"

    # ---- 展示用 -------------------------------------------------------- #
    @property
    def hit_total(self) -> int:
        return (
            self.count_300
            + self.count_100
            + self.count_50
            + self.count_geki
            + self.count_katu
            + self.count_miss
        )

    @property
    def accuracy(self) -> float:
        """按模式计算准确率（百分比）。计分规则未知时退回 300/100/50 口径。"""
        total = self.hit_total
        if total <= 0:
            return 0.0
        if self.mode == 3:  # mania: 320/300/200/100/50/0
            weighted = (
                320 * self.count_geki
                + 300 * self.count_300
                + 200 * self.count_katu
                + 100 * self.count_100
                + 50 * self.count_50
            )
            return weighted / (320.0 * total) * 100.0
        if self.mode == 1:  # taiko: 300/100
            return (2 * self.count_300 + self.count_100) / (2.0 * total) * 100.0
        if self.mode == 2:  # ctb: 300/100/50/katu
            return (
                self.count_300 + self.count_100 + self.count_50 + self.count_katu
            ) / float(total) * 100.0
        # std
        return (
            300 * self.count_300 + 100 * self.count_100 + 50 * self.count_50
        ) / (300.0 * total) * 100.0

    @property
    def mods_text(self) -> str:
        return mods_text(self.mods)

    @property
    def replay_filename(self) -> str:
        return replay_filename_for(self.beatmap_md5, self.ticks)

    def play_time_utc(self) -> Optional[_dt.datetime]:
        return ticks_to_datetime(self.ticks)

    def play_time_text(self) -> str:
        """本地时区的 'YYYY-MM-DD HH:MM:SS'，失败时退回 UTC 文本。"""
        moment = ticks_to_datetime(self.ticks)
        if moment is None:
            return "时间异常"
        try:
            local = moment.replace(tzinfo=_dt.timezone.utc).astimezone()
            return local.strftime("%Y-%m-%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            return moment.strftime("%Y-%m-%d %H:%M:%S") + " UTC"

    def to_dict(self) -> Dict:
        """给 scores.jsonl 用的人类可读结构。"""
        return {
            "beatmap_md5": self.beatmap_md5,
            "player": self.player,
            "mode": self.mode,
            "score": self.total_score,
            "accuracy": round(self.accuracy, 2),
            "max_combo": self.max_combo,
            "mods": self.mods,
            "mods_text": self.mods_text,
            "counts": {name: getattr(self, name) for name in COUNT_FIELDS},
            "perfect": self.perfect,
            "played_at": self.play_time_text(),
            "ticks": self.ticks,
            "replay_md5": self.replay_md5,
            "score_version": self.score_version,
            "online_score_id": self.online_score_id,
        }


@dataclass
class ScoresDb:
    """整个 scores.db 的内存表示：有序的 (谱面 md5, 成绩列表)。"""

    version: int
    groups: List[Tuple[str, List[Score]]]

    # ---- 统计 ---------------------------------------------------------- #
    def all_scores(self) -> Iterator[Score]:
        for _beatmap, scores in self.groups:
            for score in scores:
                yield score

    def score_count(self) -> int:
        return sum(len(scores) for _beatmap, scores in self.groups)

    def beatmap_count(self) -> int:
        return len(self.groups)

    def key_index(self) -> Dict[Tuple[str, int], Score]:
        return {score.key: score for score in self.all_scores()}

    def player_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for score in self.all_scores():
            counts[score.player] = counts.get(score.player, 0) + 1
        return counts

    def main_player(self) -> str:
        """出现次数最多的玩家名（用于界面显示和默认过滤）。"""
        counts = self.player_counts()
        if not counts:
            return ""
        return max(counts.items(), key=lambda kv: kv[1])[0]

    def extra_string_forms(self) -> Dict[str, int]:
        """统计 extra_string 的编码形式分布（诊断用）。"""
        forms: Dict[str, int] = {}
        for score in self.all_scores():
            form = score.extra_string_form
            forms[form] = forms.get(form, 0) + 1
        return forms


# --------------------------------------------------------------------------- #
# 时间换算
# --------------------------------------------------------------------------- #
def ticks_to_datetime(ticks: int) -> Optional[_dt.datetime]:
    """NET ticks -> 朴素 UTC datetime；超出范围返回 None。"""
    try:
        return _dt.datetime(1, 1, 1) + _dt.timedelta(microseconds=ticks // 10)
    except (OverflowError, ValueError):
        return None


def datetime_to_ticks(moment: _dt.datetime) -> int:
    """朴素 datetime（按 UTC 解释）-> .NET ticks。"""
    delta = moment - _dt.datetime(1, 1, 1)
    return (delta.days * 86400 + delta.seconds) * 10_000_000 + delta.microseconds * 10


def replay_filename_for(beatmap_md5: str, ticks: int) -> str:
    """按 osu!stable 的命名规则生成回放文件名。"""
    return "%s-%d.osr" % (beatmap_md5, ticks - FILETIME_EPOCH_TICKS)


def mods_text(mods: int) -> str:
    if mods == 0:
        return ""
    parts = [name for bit, name in MOD_BITS if mods & bit]
    # NC 隐含 DT，按社区习惯只显示 NC
    if "NC" in parts and "DT" in parts:
        parts.remove("DT")
    if not parts:
        return "0x%X" % mods
    return " ".join(parts)


# --------------------------------------------------------------------------- #
# 解析 / 序列化
# --------------------------------------------------------------------------- #
def read_db_version(path) -> Optional[int]:
    """只读文件头 4 字节拿 scores.db 版本号（解析失败时也能报出有用的信息）。"""
    try:
        with open(path, "rb") as handle:
            head = handle.read(4)
    except OSError:
        return None
    if len(head) < 4:
        return None
    return struct.unpack("<I", head)[0]


def parse_scores_db(buf: bytes) -> ScoresDb:
    """把 scores.db 的字节解析成 ScoresDb。结构异常时抛 FormatError（带完整上下文）。"""
    if len(buf) < 8:
        raise FormatError("scores.db 长度不足（只有 %d 字节）" % len(buf), offset=0)

    reader = _Reader(buf)
    version = reader.u32()
    group_count = reader.i32()
    if group_count < 0 or group_count > 2_000_000:
        raise FormatError("谱面组数量异常：%d（文件头 version=%d）" % (group_count, version),
                          offset=4)

    groups: List[Tuple[str, List[Score]]] = []
    seen_beatmaps = set()

    for group_index in range(group_count):
        ctx: Dict = {"group_index": group_index, "group_count": group_count}
        try:
            beatmap_md5, _raw = reader.string()
            ctx["beatmap_md5"] = beatmap_md5
            score_count = reader.i32()
            ctx["score_count"] = score_count
            if score_count < 0 or score_count > 1_000_000:
                raise FormatError(
                    "第 %d 个谱面组的成绩数量异常：%d" % (group_index, score_count),
                    offset=reader.pos - 4,
                )
            if beatmap_md5 in seen_beatmaps:
                raise FormatError("谱面 %s 出现了重复分组" % beatmap_md5,
                                  offset=reader.pos)
            seen_beatmaps.add(beatmap_md5)
        except FormatError as exc:
            raise FormatError(_describe(buf, ctx, exc), offset=exc.offset) from None

        scores: List[Score] = []
        for score_index in range(score_count):
            ctx["score_index"] = score_index
            try:
                scores.append(_read_score(reader, ctx))
            except FormatError as exc:
                raise FormatError(_describe(buf, ctx, exc), offset=exc.offset) from None
        groups.append((beatmap_md5, scores))

    if reader.pos != len(buf):
        extra = len(buf) - reader.pos
        exc = FormatError(
            "解析结束位置 %d（0x%X）与文件长度 %d 不一致：末尾多出 %d 字节。"
            "这通常意味着 osu! 新版本在成绩末尾增加了字段，本工具的解析器需要更新。"
            % (reader.pos, reader.pos, len(buf), extra),
            offset=reader.pos,
        )
        ctx = {"group_index": group_count - 1, "group_count": group_count}
        raise FormatError(_describe(buf, ctx, exc), offset=exc.offset) from None
    return ScoresDb(version=version, groups=groups)


def _describe(buf: bytes, ctx: Dict, exc: FormatError) -> str:
    """把底层 FormatError 包装成「人能直接复制给开发者」的多行说明。"""
    lines: List[str] = []
    where = []
    if ctx.get("group_count"):
        where.append("第 %d/%d 个谱面组" % (ctx.get("group_index", 0) + 1, ctx["group_count"]))
    if ctx.get("beatmap_md5"):
        where.append("谱面 %s" % ctx["beatmap_md5"])
    if ctx.get("score_count") is not None and ctx.get("score_index") is not None:
        where.append("第 %d/%d 条成绩" % (ctx["score_index"] + 1, ctx["score_count"]))
    if ctx.get("score_version") is not None:
        where.append("score_version=%s" % ctx["score_version"])
    if ctx.get("mode") is not None:
        where.append("mode=%s" % ctx["mode"])
    if where:
        lines.append("位置：" + "，".join(where))
    lines.append("原因：" + str(exc))
    if exc.offset is not None:
        lines.append("出错位置附近的数据（每行 16 字节）：")
        lines.append(hex_context(buf, exc.offset))
    lines.append(
        "提示：若 osu! 近期更新过，可能是 scores.db 格式又有变化。"
        "请把本段文字完整复制发给开发者，或在命令行运行 diag_scores_db.py 查看布局分析。"
    )
    return "\n".join(lines)


def _read_score(reader: _Reader, ctx: Dict) -> Score:
    raw_strings: Dict[str, bytes] = {}

    mode = reader.u8()
    ctx["mode"] = mode
    score_version = reader.i32()
    ctx["score_version"] = score_version

    beatmap_md5, raw_strings["beatmap_md5"] = reader.string()
    player, raw_strings["player"] = reader.string()
    replay_md5, raw_strings["replay_md5"] = reader.string()
    ctx["beatmap_md5"] = beatmap_md5

    counts = [reader.u16() for _ in COUNT_FIELDS]
    total_score = reader.i32()
    max_combo = reader.u16()
    perfect = reader.u8()
    mods = reader.i32()

    # 这就是 v1 读错的地方：官方定义是 String，空值有 0x00 和 0x0B 0x00 两种写法
    extra_string, raw_strings["extra_string"] = reader.string()

    ticks = reader.i64()
    tail = reader.take(TAIL_SIZE)          # i32(-1) + i64(online_score_id)，原样保留
    tp_extra = reader.take(TP_EXTRA_SIZE) if mods & MOD_TARGET_PRACTICE else b""

    return Score(
        mode=mode,
        score_version=score_version,
        beatmap_md5=beatmap_md5,
        player=player,
        replay_md5=replay_md5,
        count_300=counts[0],
        count_100=counts[1],
        count_50=counts[2],
        count_geki=counts[3],
        count_katu=counts[4],
        count_miss=counts[5],
        total_score=total_score,
        max_combo=max_combo,
        perfect=perfect,
        mods=mods,
        extra_string=extra_string,
        ticks=ticks,
        tail=tail,
        tp_extra=tp_extra,
        raw_strings=raw_strings,
    )


def build_scores_db(db: ScoresDb, empty_extra_as_null: bool = False) -> bytes:
    """把 ScoresDb 序列化回字节。写出前做范围检查。

    empty_extra_as_null=True 时（v1 兼容导出），空的 extra_string 统一写成
    0x00 形式：osu! 两种形式都能读，旧版 v1 工具只能读 0x00 形式。
    """
    writer = _Writer()
    writer.u32(db.version)
    writer.i32(len(db.groups))
    for beatmap_md5, scores in db.groups:
        _write_string(writer, "beatmap_md5", beatmap_md5, None, False)
        writer.i32(len(scores))
        for score in scores:
            _write_score(writer, score, empty_extra_as_null)
    return bytes(writer.buf)


def _write_string(writer: _Writer, name: str, text: str, raw: Optional[bytes],
                  force_null: bool) -> None:
    """有合法的原始编码就原样写回，否则用默认形式（0x0B + 长度）重新编码。

    force_null（v1 兼容导出）：空字符串统一写 0x00，让旧版工具也能读。
    """
    if force_null and name == "extra_string" and text == "":
        writer.raw(encode_string("", null_form=True))
        return
    if raw is not None and decode_string(raw) == text:
        writer.raw(raw)
        return
    if name == "extra_string":
        # 没有原始编码可参考时（例如测试里手工构造的成绩）：
        # 按 osu! 新版本创建成绩时的写法，用 0x00 表示「不存在」。
        writer.raw(encode_string(text, null_form=(text == "")))
        return
    writer.string(text)


def _write_score(writer: _Writer, score: Score, empty_extra_as_null: bool = False) -> None:
    if len(score.tail) != TAIL_SIZE:
        raise ValueError(
            "成绩 tail 必须是 %d 字节，实际 %d 字节" % (TAIL_SIZE, len(score.tail))
        )
    has_tp = bool(score.mods & MOD_TARGET_PRACTICE)
    if has_tp and len(score.tp_extra) != TP_EXTRA_SIZE:
        raise ValueError(
            "Target Practice 模组的成绩必须带 %d 字节的 tp_extra，实际 %d 字节"
            % (TP_EXTRA_SIZE, len(score.tp_extra))
        )
    if not has_tp and score.tp_extra:
        raise ValueError("mods 里没有 Target Practice，却带着 tp_extra 字段")

    raw = score.raw_strings
    force_null = empty_extra_as_null
    writer.u8(score.mode)
    writer.i32(score.score_version)
    _write_string(writer, "beatmap_md5", score.beatmap_md5, raw.get("beatmap_md5"), False)
    _write_string(writer, "player", score.player, raw.get("player"), False)
    _write_string(writer, "replay_md5", score.replay_md5, raw.get("replay_md5"), False)
    for name in COUNT_FIELDS:
        writer.u16(getattr(score, name))
    writer.i32(score.total_score)
    writer.u16(score.max_combo)
    writer.u8(score.perfect)
    writer.i32(score.mods)
    _write_string(writer, "extra_string", score.extra_string,
                  raw.get("extra_string"), force_null)
    writer.i64(score.ticks)
    writer.raw(score.tail)
    if score.tp_extra:
        writer.raw(score.tp_extra)


def read_scores_db(path) -> ScoresDb:
    """从磁盘读取 scores.db；失败时在报错里附带文件路径 / 大小 / 版本号。"""
    with open(path, "rb") as handle:
        buf = handle.read()
    try:
        return parse_scores_db(buf)
    except FormatError as exc:
        head = "文件：%s（%s 字节，scores.db 版本 %s）\n" % (
            path,
            format(len(buf), ","),
            struct.unpack_from("<I", buf, 0)[0] if len(buf) >= 4 else "未知",
        )
        raise FormatError(head + str(exc), offset=exc.offset) from None


def make_empty_db(version: int = 0) -> ScoresDb:
    return ScoresDb(version=version, groups=[])
