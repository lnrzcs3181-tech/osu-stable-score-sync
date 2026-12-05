# -*- coding: utf-8 -*-
"""谱面 md5 扫描与名称反查（v2）。

scores.db 里只有谱面 md5，没有歌名。为了让界面上的表格是人能看懂的，
需要扫一遍 osu! 的 Songs 目录，把每个 .osu 文件的 md5 算出来，
再反查 [Metadata] 段拿 Artist / Title / Version / Creator。

本机实测：1521 个 .osu 首次全量 md5 约 45 秒，所以必须缓存。
缓存键用 (相对路径, 大小, mtime)，谱面没变就永远不重算。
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
]

# .osu 文件里 [Metadata] 段中我们关心的键
_META_KEYS = ("Artist", "ArtistUnicode", "Title", "TitleUnicode", "Version", "Creator")

# 单个 .osu 文件大小上限，防止异常大文件拖垮扫描
_MAX_OSU_BYTES = 8 * 1024 * 1024


@dataclass
class BeatmapInfo:
    """一个谱面难度（一个 .osu 文件）。"""

    md5: str
    artist: str
    title: str
    version: str
    creator: str
    relative_path: str

    @property
    def display_name(self) -> str:
        """'Artist - Title [Version]'，缺字段时优雅退化。"""
        artist = self.artist or "未知艺术家"
        title = self.title or "未知曲名"
        text = "%s - %s" % (artist, title)
        if self.version:
            text += " [%s]" % self.version
        return text


class Md5Cache:
    """谱面 md5 的磁盘缓存。

    结构:
        {"version": 1, "entries": {"<相对路径>": {"size": .., "mtime": ..,
                                                  "md5": "..", "meta": {...}}}}
    """

    VERSION = 1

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
        if not isinstance(data, dict) or data.get("version") != self.VERSION:
            self.entries = {}
            return
        entries = data.get("entries")
        if isinstance(entries, dict):
            self.entries = entries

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


def _read_metadata(text: str) -> Dict[str, str]:
    """从 .osu 文本里抽 [Metadata] 段。"""
    meta: Dict[str, str] = {}
    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1]
            continue
        if section != "Metadata":
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip()
        if key in _META_KEYS:
            meta[key] = value.strip()
    return meta


def _pick(meta: Dict[str, str], primary: str, fallback: str) -> str:
    return meta.get(primary) or meta.get(fallback) or ""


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

    def add(self, info: BeatmapInfo) -> None:
        # 同一个 md5 可能对应多份文件副本，保留第一个即可
        self._by_md5.setdefault(info.md5, info)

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
        title = info.title or "未知曲名"
        if info.version:
            return "%s [%s]" % (title, info.version)
        return title

    def missing_md5s(self, md5s: Iterable[str]) -> List[str]:
        return sorted({md5 for md5 in md5s if md5 not in self._by_md5})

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

    for done, (absolute, size, mtime_ns) in enumerate(targets, start=1):
        if should_cancel is not None and should_cancel():
            break
        relative = os.path.relpath(absolute, songs_dir)
        seen_paths.append(relative)

        entry = cache.get(relative, size, mtime_ns) if cache is not None else None
        if entry is not None:
            index.cache_hits += 1
            md5 = entry["md5"]
            meta = entry["meta"]
        else:
            index.cache_misses += 1
            try:
                md5 = _file_md5(absolute)
                with open(absolute, "r", encoding="utf-8-sig", errors="replace") as handle:
                    text = handle.read()
            except OSError:
                continue
            meta = _read_metadata(text)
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
            )
        )
        index.scanned_files += 1

        if progress is not None and (done % 25 == 0 or done == total):
            progress(done, total, os.path.basename(absolute))

    if cache is not None:
        cache.prune(seen_paths)
        try:
            cache.save()
        except OSError:
            pass  # 缓存写不了不影响主流程

    return index
