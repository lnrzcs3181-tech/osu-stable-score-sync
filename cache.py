# -*- coding: utf-8 -*-
"""工具自己的设置和解析缓存。导入写盘、还原与诊断仍直接读取 scores.db。"""

from __future__ import annotations

import copyreg
import hashlib
import io
import json
import os
import pickle
from dataclasses import fields
from operator import attrgetter
from typing import Optional, Tuple

from osu_db import MOD_TARGET_PRACTICE, TAIL_SIZE, TP_EXTRA_SIZE, Score, ScoresDb, read_scores_db
from safety import atomic_write_bytes


def load_osu_path(settings_path: str) -> str:
    try:
        with open(settings_path, "r", encoding="utf-8") as handle:
            settings = json.load(handle)
        if (isinstance(settings, dict) and type(settings.get("version")) is int
                and settings["version"] == 1):
            path = settings.get("osu_path")
            if isinstance(path, str) and os.path.isabs(path) and "\0" not in path:
                return path
    except (OSError, ValueError, RecursionError):
        pass
    return ""


def save_osu_path(settings_path: str, folder: str) -> None:
    """由界面在成功解析后调用；只读工具目录也能照常使用。"""
    try:
        settings = {"version": 1, "osu_path": os.path.abspath(folder)}
        data = json.dumps(settings, ensure_ascii=False).encode("utf-8")
        atomic_write_bytes(settings_path, data)
    except (OSError, ValueError):
        pass


# 版本、完整性校验、源文件键分别检测格式升级、缓存损坏及游戏库变动。
_MAGIC = b"OSUSCACHE\x01"
_DIGEST_SIZE = 32
_BLOCK_SIZE = 512
_score_values = attrgetter(*(field.name for field in fields(Score)))
_SCORE_TYPES = (int, int, str, str, str) + (int,) * 10 + (str, int, bytes, bytes, dict)
_RAW_FIELDS = {"beatmap_md5", "player", "replay_md5", "extra_string"}


class _DataUnpickler(pickle.Unpickler):
    """缓存仅保存内置容器、整数、字符串和字节，不允许导入或构造成绩类。"""

    def find_class(self, module, name):
        raise pickle.UnpicklingError("缓存包含外部对象")


def _source_key(db_path):
    stat = os.stat(db_path)
    return os.path.abspath(db_path), stat.st_size, stat.st_mtime_ns


def _encode_db(key, db):
    body = io.BytesIO()
    sizes = [(name, len(scores)) for name, scores in db.groups]
    pickle.dump((key, db.version, sizes), body, protocol=4)
    for _, scores in db.groups:
        for start in range(0, len(scores), _BLOCK_SIZE):
            rows = [_score_values(score) for score in scores[start:start + _BLOCK_SIZE]]
            pickle.dump(rows, body, protocol=4)
    data = body.getvalue()
    return _MAGIC + hashlib.sha256(data).digest() + data


def _load_db(cache_path, key):
    # EXT 指令能引用当前进程预先登记的对象。正常启动没有此类登记；
    # 嵌入其他 Python 应用时保守地回源，避免从全局扩展缓存取得构造器。
    if copyreg._extension_cache or copyreg._extension_registry:
        return None
    with open(cache_path, "rb") as handle:
        if handle.read(len(_MAGIC)) != _MAGIC:
            return None
        digest = handle.read(_DIGEST_SIZE)
        if os.fstat(handle.fileno()).st_size > 8192 + 16 * key[1]:
            return None
        data = handle.read()
    if hashlib.sha256(data).digest() != digest:
        return None
    stream = io.BytesIO(data)
    cached_key, db_version, sizes = _DataUnpickler(stream).load()
    if (cached_key != key or type(db_version) is not int or not 0 <= db_version <= 0xffffffff
            or type(sizes) is not list or len(sizes) > 2_000_000):
        return None
    groups = []
    names = set()
    for name, count in sizes:
        if (type(name) is not str or name in names or type(count) is not int
                or not 0 <= count <= 1_000_000):
            return None
        names.add(name)
        scores = []
        for start in range(0, count, _BLOCK_SIZE):
            rows = _DataUnpickler(stream).load()
            if type(rows) is not list or len(rows) != min(count - start, _BLOCK_SIZE):
                return None
            for row in rows:
                if type(row) is not tuple or tuple(map(type, row)) != _SCORE_TYPES:
                    return None
                score = Score(*row)
                expected_tp = TP_EXTRA_SIZE if score.mods & MOD_TARGET_PRACTICE else 0
                if (len(score.tail) != TAIL_SIZE or len(score.tp_extra) != expected_tp
                        or score.raw_strings.keys() != _RAW_FIELDS
                        or any(type(value) is not bytes for value in score.raw_strings.values())):
                    return None
                scores.append(score)
        groups.append((name, scores))
    if stream.read(1):
        return None
    return ScoresDb(db_version, groups)


SourceKey = Tuple[str, int, int]


def read_db_for_display(db_path: str, cache_path: str) -> Tuple[ScoresDb, Optional[SourceKey]]:
    """返回解析结果及可写入缓存的源文件键。缓存命中或游戏库变动时无需写。"""
    key = _source_key(db_path)
    try:
        db = _load_db(cache_path, key)
        if db is not None and _source_key(db_path) == key:
            return db, None
    except Exception:  # EOF、错误 pickle 等不影响原始库的读取
        pass
    db = read_scores_db(db_path)
    try:
        if _source_key(db_path) == key:
            return db, key
    except OSError:
        pass
    return db, None


def save_parsed_cache(cache_path: str, key: SourceKey, db: ScoresDb) -> None:
    """可在首屏显示后调用。写之前再次验证源文件，只发布完整的缓存。"""
    try:
        if _source_key(key[0]) != key:
            return
        data = _encode_db(key, db)
        if _source_key(key[0]) == key:
            atomic_write_bytes(cache_path, data)
    except (OSError, ValueError, OverflowError):
        pass


def read_cached_db(db_path: str, cache_path: str) -> ScoresDb:
    """同步调用保持读完即落盘的行为，写缓存失败不影响读取原始库。"""
    db, key = read_db_for_display(db_path, cache_path)
    if key is not None:
        save_parsed_cache(cache_path, key, db)
    return db
