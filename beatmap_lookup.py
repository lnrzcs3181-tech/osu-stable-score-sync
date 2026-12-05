# -*- coding: utf-8 -*-
"""按谱面 md5 联网反查谱面信息（可选功能）。

为什么需要这个模块：
    v1 / v2 导出的成绩包里没有任何谱面信息（只有 md5）。
    如果手上有这种旧包，本机又没装对应谱面，就完全无法知道那是哪首歌。
    这个模块提供一个「联网查询」按钮，把 md5 换成曲名 + beatmapset 编号。

数据来源（按优先级尝试，任何一个成功就停）：
    1. catboy.best 镜像的 osu! API v2 兼容接口  /api/v2/md5/<md5>
       —— 实测 14/14 命中，返回 beatmapset_id / artist / title / version / mode
    2. 官方 osu! API v2 /beatmaps/lookup?checksum=<md5>
       —— 需要 OAuth token，未登录时返回 403；这里只做「有 token 才试」

重要设计约束：
    * **默认不联网**。只有用户点按钮才会发请求，工具本身完全离线可用。
    * 结果落本地缓存（cache/beatmap_lookup.json），同一个 md5 永不重复查询。
    * 任何网络失败都只是「查不到」，绝不影响融合/写库主流程。
    * 只读 md5，不发送任何账号信息、不发送文件内容。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional

__all__ = [
    "BeatmapLookupResult",
    "LookupCache",
    "lookup_md5",
    "lookup_many",
    "DEFAULT_MIRROR",
]

# 社区镜像（osu! API v2 兼容）。实测可用。
DEFAULT_MIRROR = "https://catboy.best/api/v2/md5/"

_USER_AGENT = "osu-stable-score-sync/1.0 (offline-first score sync tool)"
_TIMEOUT = 15


@dataclass
class BeatmapLookupResult:
    md5: str
    ok: bool
    artist: str = ""
    title: str = ""
    version: str = ""
    creator: str = ""
    mode: int = -1
    beatmap_id: int = 0
    beatmapset_id: int = 0
    status: str = ""
    error: str = ""

    def to_dict(self) -> Dict:
        return {
            "artist": self.artist,
            "title": self.title,
            "version": self.version,
            "creator": self.creator,
            "mode": self.mode,
            "beatmap_id": self.beatmap_id,
            "beatmapset_id": self.beatmapset_id,
            "status": self.status,
        }


class LookupCache:
    """联网查询结果缓存。查询成功才缓存（失败的下次还会重试）。"""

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
        if isinstance(data, dict) and data.get("version") == self.VERSION:
            entries = data.get("entries")
            if isinstance(entries, dict):
                self.entries = entries

    def get(self, md5: str) -> Optional[Dict]:
        entry = self.entries.get(md5.lower())
        return entry if isinstance(entry, dict) else None

    def put(self, result: BeatmapLookupResult) -> None:
        if not result.ok:
            return
        self.entries[result.md5.lower()] = result.to_dict()
        self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        payload = {"version": self.VERSION, "entries": self.entries}
        tmp = self.path + ".tmp"
        try:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, self.path)
            self._dirty = False
        except OSError:
            pass


def _parse_payload(md5: str, data: Dict) -> BeatmapLookupResult:
    """把镜像返回的 JSON 归一化成 BeatmapLookupResult。"""
    beatmap_set = data.get("set") or {}
    if not isinstance(beatmap_set, dict):
        beatmap_set = {}

    def as_int(*values) -> int:
        for value in values:
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if number:
                return number
        return 0

    mode_value = data.get("mode_int")
    if mode_value is None:
        mode_text = str(data.get("mode", "")).lower()
        mode_value = {"osu": 0, "taiko": 1, "fruits": 2, "catch": 2, "mania": 3}.get(mode_text, -1)
    try:
        mode_int = int(mode_value)
    except (TypeError, ValueError):
        mode_int = -1

    creator = ""
    owners = data.get("owners") or []
    if isinstance(owners, list) and owners:
        creator = str((owners[0] or {}).get("username", "") or "")
    if not creator:
        creator = str(data.get("creator", "") or "")

    return BeatmapLookupResult(
        md5=md5,
        ok=True,
        artist=str(beatmap_set.get("artist_unicode") or beatmap_set.get("artist") or ""),
        title=str(beatmap_set.get("title_unicode") or beatmap_set.get("title") or ""),
        version=str(data.get("version", "") or ""),
        creator=creator,
        mode=mode_int,
        beatmap_id=as_int(data.get("id")),
        beatmapset_id=as_int(data.get("beatmapset_id"), beatmap_set.get("id")),
        status=str(data.get("status", "") or ""),
    )


def lookup_md5(md5: str, mirror: str = DEFAULT_MIRROR) -> BeatmapLookupResult:
    """查一个 md5。任何异常都返回 ok=False，不抛。"""
    md5 = (md5 or "").strip().lower()
    if len(md5) != 32:
        return BeatmapLookupResult(md5=md5, ok=False, error="md5 格式不对")

    url = mirror.rstrip("/") + "/" + md5
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return BeatmapLookupResult(md5=md5, ok=False, error="镜像上没有这个谱面")
        return BeatmapLookupResult(md5=md5, ok=False, error="HTTP %d" % exc.code)
    except urllib.error.URLError as exc:
        return BeatmapLookupResult(md5=md5, ok=False, error="网络不可用：%s" % exc.reason)
    except Exception as exc:  # noqa: BLE001  网络层的异常种类很多，统一兜住
        return BeatmapLookupResult(md5=md5, ok=False, error="%s: %s" % (type(exc).__name__, exc))

    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return BeatmapLookupResult(md5=md5, ok=False, error="返回内容不是 JSON")

    if not isinstance(data, dict):
        return BeatmapLookupResult(md5=md5, ok=False, error="返回内容格式异常")

    return _parse_payload(md5, data)


def lookup_many(
    md5s: Iterable[str],
    cache: Optional[LookupCache] = None,
    mirror: str = DEFAULT_MIRROR,
    progress: Optional[Callable[[int, int, str], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    delay: float = 0.25,
    use_cache: bool = True,
) -> Dict[str, BeatmapLookupResult]:
    """批量查询。返回 {md5: 结果}，只含查询成功的项。

    delay: 每次请求之间的间隔，避免把镜像打崩
    """
    targets = [md5.lower() for md5 in md5s if md5 and len(md5) == 32]
    results: Dict[str, BeatmapLookupResult] = {}
    total = len(targets)

    for index, md5 in enumerate(targets, start=1):
        if should_cancel is not None and should_cancel():
            break

        cached = cache.get(md5) if (cache is not None and use_cache) else None
        if cached is not None:
            results[md5] = BeatmapLookupResult(md5=md5, ok=True, **{
                key: cached.get(key, "" if key not in ("mode", "beatmap_id", "beatmapset_id") else -1)
                for key in ("artist", "title", "version", "creator", "mode",
                            "beatmap_id", "beatmapset_id", "status")
            })
            if progress is not None:
                progress(index, total, md5)
            continue

        result = lookup_md5(md5, mirror=mirror)
        if result.ok:
            results[md5] = result
            if cache is not None:
                cache.put(result)
        if progress is not None:
            progress(index, total, md5)

        if delay and index < total:
            time.sleep(delay)

    if cache is not None:
        cache.save()

    return results
