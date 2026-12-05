# -*- coding: utf-8 -*-
"""谱面 md5 扫描、名称与谱面集（beatmapset）反查。

scores.db 里只有谱面 md5，既没有歌名也没有 beatmapset 编号。
为了让界面上的表格是人能看懂的、并且能直接跳到 osu! 官网下载缺失谱面，
需要扫一遍 osu! 的 Songs 目录，把每个 .osu 文件的 md5 算出来，
再读 [Metadata] 段拿 Artist / Title / Version / Creator / BeatmapID / BeatmapSetID。

为什么从 .osu 文件里读而不是解析 osu!.db：
    osu!.db 是二进制且随版本变化，字段极多（20+ 个区段），解析风险高；
    .osu 是纯文本，[Metadata] 段里官方就写了 BeatmapSetID，稳定且零风险。
    本机实测：1521 个 .osu 里 1480 个有有效 BeatmapSetID（其余 41 个是
    本地自制/未提交的谱面，本来就没有官网编号）。

性能：1521 个文件首次全量 md5 约 45 秒，所以必须缓存。
缓存键用 (相对路径, 大小, mtime)，谱面没变就永不重算。
v3 新增了 BeatmapSetID 等字段，用 meta_v 标记版本：
    老缓存（meta_v 缺失）只需重新读一遍文本（不重算 md5），避免二次 45 秒。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

__all__ = [
    "BeatmapInfo",
    "BeatmapIndex",
    "Md5Cache",
    "scan_beatmaps",
    "MODE_NAMES",
    "mode_name",
    "beatmapset_url",
    "beatmap_url",
    "beatmapset_search_url",
]

# .osu 文件里 [Metadata] 段中我们关心的键
_META_KEYS = (
    "Artist",
    "ArtistUnicode",
    "Title",
    "TitleUnicode",
    "Version",
    "Creator",
    "BeatmapID",
    "BeatmapSetID",
)

# [General] 段里我们关心的键
_GENERAL_KEYS = ("Mode",)

# 单个 .osu 文件大小上限，防止异常大文件拖垮扫描
_MAX_OSU_BYTES = 8 * 1024 * 1024

# 缓存里 meta 的结构版本。加字段就 +1，老缓存会自动做「只读文本、不重算 md5」的增量刷新。
# v2 -> v3：meta 里新增了 Mode（之前只在内存里有，缓存命中时拿不到）。
_META_VERSION = 3

MODE_NAMES = {0: "osu!", 1: "taiko", 2: "catch", 3: "mania"}

OSU_BASE = "https://osu.ppy.sh"


def mode_name(mode: int) -> str:
    return MODE_NAMES.get(mode, "未知")


def beatmapset_url(beatmapset_id: int) -> str:
    """谱面集官网地址；编号无效时返回空串。"""
    if not beatmapset_id or beatmapset_id <= 0:
        return ""
    return "%s/beatmapsets/%d" % (OSU_BASE, beatmapset_id)


def beatmap_url(beatmap_id: int) -> str:
    if not beatmap_id or beatmap_id <= 0:
        return ""
    return "%s/beatmaps/%d" % (OSU_BASE, beatmap_id)


def beatmapset_search_url(keyword: str) -> str:
    """按曲名搜索谱面集的地址（没有 beatmapset 编号时的退路）。"""
    from urllib.parse import quote

    keyword = (keyword or "").strip()
    if not keyword:
        return ""
    return "%s/beatmapsets?q=%s" % (OSU_BASE, quote(keyword))


@dataclass
class BeatmapInfo:
    """一个谱面难度（一个 .osu 文件）。"""

    md5: str
    artist: str
    title: str
    version: str
    creator: str
    relative_path: str
    beatmap_id: int = 0
    beatmapset_id: int = 0
    mode: int = -1

    @property
    def display_name(self) -> str:
        """'Artist - Title [Version]'，缺字段时优雅退化。"""
        artist = self.artist or "未知艺术家"
        title = self.title or "未知曲名"
        text = "%s - %s" % (artist, title)
        if self.version:
            text += " [%s]" % self.version
        return text

    @property
    def short_display(self) -> str:
        title = self.title or "未知曲名"
        if self.version:
            return "%s [%s]" % (title, self.version)
        return title

    @property
    def mode_text(self) -> str:
        return mode_name(self.mode) if self.mode >= 0 else ""

    @property
    def set_url(self) -> str:
        return beatmapset_url(self.beatmapset_id)

    @property
    def map_url(self) -> str:
        return beatmap_url(self.beatmap_id)

    @property
    def search_url(self) -> str:
        """没有 beatmapset 编号时，用「艺术家 + 曲名」搜一个链接出来。"""
        keyword = " ".join(part for part in (self.artist, self.title) if part)
        return beatmapset_search_url(keyword)

    @property
    def best_url(self) -> str:
        return self.set_url or self.search_url

    def to_pack_dict(self) -> Dict:
        """写进成绩包的精简结构（只留对端展示和下载需要的东西）。"""
        return {
            "artist": self.artist,
            "title": self.title,
            "version": self.version,
            "creator": self.creator,
            "mode": self.mode,
            "beatmap_id": self.beatmap_id,
            "beatmapset_id": self.beatmapset_id,
        }

    @staticmethod
    def from_pack_dict(md5: str, data: Dict) -> "BeatmapInfo":
        def as_int(key: str) -> int:
            try:
                return int(data.get(key, 0) or 0)
            except (TypeError, ValueError):
                return 0

        return BeatmapInfo(
            md5=md5,
            artist=str(data.get("artist", "") or ""),
            title=str(data.get("title", "") or ""),
            version=str(data.get("version", "") or ""),
            creator=str(data.get("creator", "") or ""),
            relative_path="",
            beatmap_id=as_int("beatmap_id"),
            beatmapset_id=as_int("beatmapset_id"),
            mode=as_int("mode") if data.get("mode") is not None else -1,
        )


class Md5Cache:
    """谱面 md5 的磁盘缓存。

    结构:
        {"version": 2, "entries": {"<相对路径>": {"size": .., "mtime": ..,
                                                  "md5": "..", "meta": {...}}}}
    """

    VERSION = 2

    def __init__(self, path: str) -> None:
        self.path = path
        self.entries: Dict[str, Dict] = {}
        self._dirty = False
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            self.entries = {}
            return
        if not isinstance(data, dict):
            self.entries = {}
            return
        # 兼容 v1/v2 的缓存版本号：条目结构相同，只是 meta 少了新字段。
        # 不能直接丢弃，否则用户要再等 45 秒重算全部 md5。
        version = data.get("version")
        if version not in (1, 2):
            self.entries = {}
            return
        entries = data.get("entries")
        if isinstance(entries, dict):
            self.entries = entries
            if version == 1:
                self._dirty = True

    def get(self, relative_path: str, size: int, mtime_ns: int) -> Optional[Dict]:
        entry = self.entries.get(relative_path)
        if not isinstance(entry, dict):
            return None
        if entry.get("size") != size or entry.get("mtime") != mtime_ns:
            return None
        md5 = entry.get("md5")
        meta = entry.get("meta")
        if not isinstance(md5, str) or len(md5) != 32 or not isinstance(meta, dict):
            return None
        return entry

    def put(self, relative_path: str, size: int, mtime_ns: int,
            md5: str, meta: Dict[str, str]) -> None:
        self.entries[relative_path] = {
            "size": size,
            "mtime": mtime_ns,
            "md5": md5,
            "meta": meta,
        }
        self._dirty = True

    def update_meta(self, relative_path: str, meta: Dict[str, str]) -> None:
        """只更新 meta，保留原有 md5（v3 增量升级用）。"""
        entry = self.entries.get(relative_path)
        if not isinstance(entry, dict):
            return
        entry["meta"] = meta
        self._dirty = True

    def prune(self, valid_paths: Iterable[str]) -> None:
        """丢掉已经不存在的文件，防止缓存无限增长。"""
        keep = set(valid_paths)
        stale = [key for key in self.entries if key not in keep]
        for key in stale:
            del self.entries[key]
            self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        payload = {"version": self.VERSION, "entries": self.entries}
        tmp_path = self.path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, self.path)
        self._dirty = False


def _read_sections(text: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """从 .osu 文本里抽 [General] 和 [Metadata] 段。"""
    meta: Dict[str, str] = {}
    general: Dict[str, str] = {}
    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1]
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip()
        if section == "Metadata" and key in _META_KEYS:
            meta[key] = value.strip()
        elif section == "General" and key in _GENERAL_KEYS:
            general[key] = value.strip()
    # Mode 也塞进 meta 一起缓存：否则缓存命中时拿不到模式（曾经的 bug）
    meta["Mode"] = general.get("Mode", "")
    meta["meta_v"] = str(_META_VERSION)
    return meta, general


def _read_metadata(text: str) -> Dict[str, str]:
    """兼容旧调用：只要 Metadata（已含 meta_v 标记）。"""
    return _read_sections(text)[0]


def _pick(meta: Dict[str, str], primary: str, fallback: str) -> str:
    return meta.get(primary) or meta.get(fallback) or ""


def _to_int(value, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _file_md5(path: str) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


class BeatmapIndex:
    """md5 -> BeatmapInfo 的索引。"""

    def __init__(self) -> None:
        self._by_md5: Dict[str, BeatmapInfo] = {}
        self.scanned_files = 0
        self.cache_hits = 0
        self.cache_misses = 0
        self.meta_refreshed = 0     # v3：老缓存补字段的次数
        self.with_set_id = 0        # 有 beatmapset 编号的谱面数

    def add(self, info: BeatmapInfo) -> None:
        # 同一个 md5 可能对应多份文件副本，保留第一个即可
        if info.md5 in self._by_md5:
            return
        self._by_md5[info.md5] = info
        if info.beatmapset_id > 0:
            self.with_set_id += 1

    def get(self, md5: str) -> Optional[BeatmapInfo]:
        return self._by_md5.get(md5)

    def name_of(self, md5: str) -> str:
        info = self._by_md5.get(md5)
        if info is None:
            return "未知谱面（本机缺少该谱面）"
        return info.display_name

    def short_name_of(self, md5: str) -> str:
        """表格用短名：'曲名 [难度]'，未知时给 md5 前 8 位。"""
        info = self._by_md5.get(md5)
        if info is None:
            return "未知谱面 %s…" % md5[:8]
        return info.short_display

    def missing_md5s(self, md5s: Iterable[str]) -> List[str]:
        return sorted({md5 for md5 in md5s if md5 not in self._by_md5})

    def md5_set(self) -> set:
        """本机 Songs 里实际存在的全部谱面 md5。

        注意：判断「某谱面是否缺失」必须用这个集合，
        而不是「目标 scores.db 里有成绩的谱面」——
        后者会漏掉「装了谱面但还没打过」的情况，导致误报缺失。
        """
        return set(self._by_md5.keys())

    def export_subset(self, md5s: Iterable[str]) -> Dict[str, Dict]:
        """给成绩包用的 {md5: 精简信息}，只含有信息的谱面。"""
        result: Dict[str, Dict] = {}
        for md5 in md5s:
            info = self._by_md5.get(md5)
            if info is not None:
                result[md5] = info.to_pack_dict()
        return result

    def __len__(self) -> int:
        return len(self._by_md5)


def scan_beatmaps(
    songs_dir: str,
    cache: Optional[Md5Cache] = None,
    progress=None,
    should_cancel=None,
) -> BeatmapIndex:
    """扫描 Songs 目录，建立 md5 -> 谱面信息 的索引。

    progress(done, total, note)  可选回调，用于界面进度条
    should_cancel()              可选回调，返回 True 时提前结束
    """
    index = BeatmapIndex()
    if not os.path.isdir(songs_dir):
        return index

    targets: List[Tuple[str, int, int]] = []  # (绝对路径, size, mtime_ns)
    for root, _dirs, files in os.walk(songs_dir):
        for name in files:
            if not name.lower().endswith(".osu"):
                continue
            absolute = os.path.join(root, name)
            try:
                stat = os.stat(absolute)
            except OSError:
                continue
            if stat.st_size > _MAX_OSU_BYTES:
                continue
            targets.append((absolute, stat.st_size, stat.st_mtime_ns))

    total = len(targets)
    seen_paths: List[str] = []

    cancelled = False
    for done, (absolute, size, mtime_ns) in enumerate(targets, start=1):
        if should_cancel is not None and should_cancel():
            cancelled = True
            break
        relative = os.path.relpath(absolute, songs_dir)
        seen_paths.append(relative)

        entry = cache.get(relative, size, mtime_ns) if cache is not None else None
        general: Dict[str, str] = {}

        if entry is not None and entry.get("meta", {}).get("meta_v") == str(_META_VERSION):
            index.cache_hits += 1
            md5 = entry["md5"]
            meta = entry["meta"]
        elif entry is not None:
            # 老缓存：md5 还有效，只是缺 v3 的新字段。
            # 只重读文本（毫秒级），不重算 md5（45 秒级）。
            index.cache_hits += 1
            index.meta_refreshed += 1
            md5 = entry["md5"]
            try:
                with open(absolute, "r", encoding="utf-8-sig", errors="replace") as handle:
                    meta, general = _read_sections(handle.read())
            except OSError:
                meta = entry.get("meta") or {}
            else:
                if cache is not None:
                    cache.update_meta(relative, meta)
        else:
            index.cache_misses += 1
            try:
                md5 = _file_md5(absolute)
                with open(absolute, "r", encoding="utf-8-sig", errors="replace") as handle:
                    meta, general = _read_sections(handle.read())
            except OSError:
                continue
            if cache is not None:
                cache.put(relative, size, mtime_ns, md5, meta)

        index.add(
            BeatmapInfo(
                md5=md5,
                artist=_pick(meta, "ArtistUnicode", "Artist"),
                title=_pick(meta, "TitleUnicode", "Title"),
                version=meta.get("Version", ""),
                creator=meta.get("Creator", ""),
                relative_path=relative,
                beatmap_id=_to_int(meta.get("BeatmapID")),
                beatmapset_id=_to_int(meta.get("BeatmapSetID")),
                mode=_to_int(meta.get("Mode"), -1) if meta.get("Mode") else -1,
            )
        )
        index.scanned_files += 1

        if progress is not None and (done % 25 == 0 or done == total):
            progress(done, total, os.path.basename(absolute))

    if cache is not None:
        if not cancelled:
            # 取消时不能 prune：没扫到的文件会被当成「已删除」而丢掉缓存
            cache.prune(seen_paths)
        try:
            cache.save()
        except OSError:
            pass  # 缓存写不了不影响主流程

    if cancelled:
        # 不能把半截索引当完整结果交回去：没扫到的谱面会被 GUI 当成
        # 「本机缺失」，进而给出错误的下载链接。明确抛取消，调用方保留旧索引。
        raise InterruptedError("已取消谱面扫描")

    return index
