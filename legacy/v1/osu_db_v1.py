# -*- coding: utf-8 -*-
"""osu!stable scores.db 读写（v1）。

本模块只负责「二进制 <-> Python 对象」的转换，不含任何业务判断，
方便单独测试，也方便其它 AI 审查。

文件格式（在本机真实数据上逐字节 round-trip 验证通过）：

    u32  version
    i32  group_count
    重复 group_count 次:
        string  beatmap_md5          # 组键，32 位小写十六进制
        i32     score_count
        重复 score_count 次:
            u8      mode             # 0=std 1=taiko 2=ctb 3=mania
            i32     score_version    # 例如 20251128
            string  beatmap_md5      # 与组键相同
            string  player
            string  replay_md5
            u16 x6  count300, count100, count50, count_geki, count_katu, count_miss
            i32     total_score
            u16     max_combo
            u8      perfect
            i32     mods
            u8      extra_byte       # 实测恒为 0，语义未知 -> 原样保留
            i64     ticks            # .NET UTC ticks（0001-01-01 起算）
            12 bytes tail            # 实测 FF FF FF FF + i32 + i32，语义未知 -> 原样保留

    string = 0x00（空串）或 0x0B + ULEB128(字节长度) + UTF-8 字节

    注意：实测 osu!stable 写空串用的是 0x0B + 长度 0，而不是 0x00。
    读取端两种都接受，写出端统一用 0x0B 形式以保持字节级一致。

设计原则：
    * 未知字段（extra_byte / tail）一律原样搬运，绝不猜测其含义；
    * 读取时严格校验结构，结构不符就抛 FormatError，宁可不写也不写坏；
    * 写出前做范围检查，避免出现 osu! 无法解析的值。
"""

from __future__ import annotations

import datetime as _dt
import struct
from dataclasses import dataclass
from typing import Dict, Iterator, List, Sequence, Tuple

__all__ = [
    "FILETIME_EPOCH_TICKS",
    "FormatError",
    "Score",
    "ScoresDb",
    "parse_scores_db",
    "build_scores_db",
    "read_scores_db",
    "ticks_to_datetime",
    "datetime_to_ticks",
    "replay_filename_for",
    "MOD_BITS",
    "mods_text",
]

# Windows FILETIME 纪元(1601-01-01) 与 .NET ticks 纪元(0001-01-01) 的差值。
# 回放文件名中的时间戳 = ticks - 本常量（实测 1197/1197 个文件吻合）。
FILETIME_EPOCH_TICKS = 504_911_232_000_000_000

TAIL_SIZE = 12
MARKER_EMPTY = 0x00
MARKER_STRING = 0x0B

# 单条成绩里 u16 计数字段的顺序，解析/写回都用它，避免手写 6 个字段顺序出错
COUNT_FIELDS = (
    "count_300",
    "count_100",
    "count_50",
    "count_geki",
    "count_katu",
    "count_miss",
)

# mods 位标记（osu!stable 定义）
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
    (1 << 23, "TG"),
    (1 << 24, "9K"),
    (1 << 25, "CO"),
    (1 << 26, "1K"),
    (1 << 27, "3K"),
    (1 << 28, "2K"),
    (1 << 29, "V2"),
    (1 << 30, "MR"),
)


class FormatError(Exception):
    """scores.db 结构与预期不符（多半是 osu! 版本差异）。"""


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
                "文件在偏移 %d 处提前结束（还需要 %d 字节，总共 %d 字节）"
                % (self.pos, n, len(self.buf))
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
                raise FormatError("ULEB128 长度字段异常（超过 63 位）")

    def string(self) -> str:
        marker = self.u8()
        if marker == MARKER_EMPTY:
            return ""
        if marker != MARKER_STRING:
            raise FormatError(
                "偏移 %d 处字符串标记异常：0x%02X（期望 0x00 或 0x0B）"
                % (self.pos - 1, marker)
            )
        length = self.uleb()
        if length > (1 << 20):
            raise FormatError("偏移 %d 处字符串长度异常：%d" % (self.pos, length))
        return self.take(length).decode("utf-8", "replace")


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

    def uleb(self, value: int) -> None:
        if value < 0:
            raise ValueError("ULEB128 不能为负数")
        while True:
            byte = value & 0x7F
            value >>= 7
            if value:
                self.buf.append(byte | 0x80)
            else:
                self.buf.append(byte)
                return

    def string(self, text: str) -> None:
        """写字符串。

        实测：osu!stable 写「空字符串」用的是 0x0B + ULEB(0)，
        而不是 0x00 标记。本机真实库 3579 个字符串里，空串全部是
        0x0B 0x00 形式，0x00 标记一次都没出现。
        为了写出来的文件与 osu! 自己写的完全一致（可逐字节比对），
        这里统一用 0x0B 形式；读取端两种都接受。
        """
        payload = text.encode("utf-8")
        self.buf.append(MARKER_STRING)
        self.uleb(len(payload))
        if payload:
            self.buf += payload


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
    extra_byte: int
    ticks: int
    tail: bytes

    # ---- 身份 ---------------------------------------------------------- #
    @property
    def key(self) -> Tuple[str, int]:
        """跨机器唯一的身份键：(谱面 md5, 游玩时刻 ticks)。

        实测：目标库 1025 条、回放 1197 条，(谱面, ticks) 全部唯一，
        因此用它可以做到「同一份成绩包反复导入天然幂等」。
        """
        return (self.beatmap_md5, self.ticks)

    @property
    def identity(self) -> Tuple:
        """判断「是不是同一次游玩」的语义字段。

        刻意排除 replay_md5 与 score_version：
        replay_md5 在 db 与 .osr 之间本来就不一致（实测 782/1025），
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

    def play_time_utc(self) -> _dt.datetime | None:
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


# --------------------------------------------------------------------------- #
# 时间换算
# --------------------------------------------------------------------------- #
def ticks_to_datetime(ticks: int) -> _dt.datetime | None:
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
def parse_scores_db(buf: bytes) -> ScoresDb:
    """把 scores.db 的字节解析成 ScoresDb。结构异常时抛 FormatError。"""
    if len(buf) < 8:
        raise FormatError("scores.db 长度不足（%d 字节）" % len(buf))

    reader = _Reader(buf)
    version = reader.u32()
    group_count = reader.i32()
    if group_count < 0 or group_count > 2_000_000:
        raise FormatError("谱面组数量异常：%d" % group_count)

    groups: List[Tuple[str, List[Score]]] = []
    seen_beatmaps = set()

    for group_index in range(group_count):
        beatmap_md5 = reader.string()
        score_count = reader.i32()
        if score_count < 0 or score_count > 1_000_000:
            raise FormatError(
                "第 %d 个谱面组的成绩数量异常：%d" % (group_index, score_count)
            )
        if beatmap_md5 in seen_beatmaps:
            raise FormatError("谱面 %s 出现了重复分组" % beatmap_md5)
        seen_beatmaps.add(beatmap_md5)

        scores: List[Score] = []
        for _ in range(score_count):
            scores.append(_read_score(reader))
        groups.append((beatmap_md5, scores))

    if reader.pos != len(buf):
        raise FormatError(
            "解析结束位置 %d 与文件长度 %d 不一致（末尾多出 %d 字节）"
            % (reader.pos, len(buf), len(buf) - reader.pos)
        )
    return ScoresDb(version=version, groups=groups)


def _read_score(reader: _Reader) -> Score:
    mode = reader.u8()
    score_version = reader.i32()
    beatmap_md5 = reader.string()
    player = reader.string()
    replay_md5 = reader.string()
    counts = [reader.u16() for _ in COUNT_FIELDS]
    total_score = reader.i32()
    max_combo = reader.u16()
    perfect = reader.u8()
    mods = reader.i32()
    extra_byte = reader.u8()
    ticks = reader.i64()
    tail = reader.take(TAIL_SIZE)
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
        extra_byte=extra_byte,
        ticks=ticks,
        tail=tail,
    )


def build_scores_db(db: ScoresDb) -> bytes:
    """把 ScoresDb 序列化回字节。写出前做范围检查。"""
    writer = _Writer()
    writer.u32(db.version)
    writer.i32(len(db.groups))
    for beatmap_md5, scores in db.groups:
        writer.string(beatmap_md5)
        writer.i32(len(scores))
        for score in scores:
            _write_score(writer, score)
    return bytes(writer.buf)


def _write_score(writer: _Writer, score: Score) -> None:
    if len(score.tail) != TAIL_SIZE:
        raise ValueError(
            "成绩 tail 必须是 %d 字节，实际 %d 字节" % (TAIL_SIZE, len(score.tail))
        )
    writer.u8(score.mode)
    writer.i32(score.score_version)
    writer.string(score.beatmap_md5)
    writer.string(score.player)
    writer.string(score.replay_md5)
    for name in COUNT_FIELDS:
        writer.u16(getattr(score, name))
    writer.i32(score.total_score)
    writer.u16(score.max_combo)
    writer.u8(score.perfect)
    writer.i32(score.mods)
    writer.u8(score.extra_byte)
    writer.i64(score.ticks)
    writer.raw(score.tail)


def read_scores_db(path) -> ScoresDb:
    """从磁盘读取 scores.db。"""
    with open(path, "rb") as handle:
        return parse_scores_db(handle.read())


def make_empty_db(version: int = 0) -> ScoresDb:
    return ScoresDb(version=version, groups=[])
