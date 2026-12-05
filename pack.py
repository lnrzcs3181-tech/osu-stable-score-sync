# -*- coding: utf-8 -*-
"""成绩包（导出 / 读取）。

包结构（zip 或解压后的文件夹都支持导入）：

    osu-scores-<玩家>-<机器名>-<时间>/
    ├── manifest.json    元信息
    ├── scores.jsonl     每条成绩一行 JSON（人类可读，便于人工核对）
    ├── scores.db        源端原始副本（只读凭证，用于排查/回退，不直接覆盖目标）
    └── replays/         可选，*.osr

两档体积：
    轻量（仅成绩）  ~150 KB
    完整（含回放）  ~10 MB

兼容性：v3 能读 v1/v2 生成的包（schema 1），
导出时默认仍用 v1 兼容编码，让旧版工具也能读取（osu! 两种编码都认）。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from osu_db import ScoresDb, Score, build_scores_db, parse_scores_db
from safety import atomic_write_bytes, file_md5, unique_temp_dir

__all__ = [
    "SCHEMA_VERSION",
    "Manifest",
    "ExportResult",
    "LoadedPack",
    "default_pack_name",
    "export_pack",
    "load_pack",
    "pack_is_zip",
    "extract_pack",
    "cleanup_extracted",
    "PACK_FILE_MANIFEST",
    "PACK_FILE_SCORES_DB",
    "PACK_FILE_SCORES_JSONL",
    "PACK_FILE_BEATMAPS",
    "PACK_DIR_REPLAYS",
]

# schema 2（v3）：新增 beatmaps.json，记录每个谱面的曲名与 beatmapset 编号。
# v3 读取端仍然完整支持 schema 1（v1/v2 导出的包，里面没有谱面信息）。
SCHEMA_VERSION = 2

PACK_FILE_MANIFEST = "manifest.json"
PACK_FILE_SCORES_DB = "scores.db"
PACK_FILE_SCORES_JSONL = "scores.jsonl"
PACK_FILE_BEATMAPS = "beatmaps.json"
PACK_DIR_REPLAYS = "replays"


# --------------------------------------------------------------------------- #
# manifest
# --------------------------------------------------------------------------- #
@dataclass
class Manifest:
    schema: int = SCHEMA_VERSION
    tool_version: str = "1.0.0"
    created_at_utc: str = ""
    created_at_local: str = ""
    hostname: str = ""
    player_name: str = ""
    osu_path: str = ""
    osu_build: str = ""
    scores_db_version: int = 0
    scores_db_sha256: str = ""
    includes_replays: bool = False
    score_count: int = 0
    beatmap_count: int = 0
    replay_count: int = 0
    replay_bytes: int = 0
    scope: str = "all"
    notes: str = ""
    # v3 新增
    beatmaps_with_set_id: int = 0
    has_beatmap_info: bool = False

    def to_dict(self) -> Dict:
        return {
            "schema": self.schema,
            "tool_version": self.tool_version,
            "created_at_utc": self.created_at_utc,
            "created_at_local": self.created_at_local,
            "source": {
                "hostname": self.hostname,
                "player_name": self.player_name,
                "osu_path": self.osu_path,
                "osu_build": self.osu_build,
            },
            "scores_db": {
                "version": self.scores_db_version,
                "sha256": self.scores_db_sha256,
            },
            "counts": {
                "scores": self.score_count,
                "beatmaps": self.beatmap_count,
                "replays": self.replay_count,
                "replay_bytes": self.replay_bytes,
                "beatmaps_with_set_id": self.beatmaps_with_set_id,
            },
            "includes_replays": self.includes_replays,
            "has_beatmap_info": self.has_beatmap_info,
            "beatmaps_file": PACK_FILE_BEATMAPS if self.has_beatmap_info else "",
            "scope": self.scope,
            "notes": self.notes,
        }

    @staticmethod
    def from_dict(data: Dict) -> "Manifest":
        source = data.get("source") or {}
        scores_db = data.get("scores_db") or {}
        counts = data.get("counts") or {}
        return Manifest(
            schema=int(data.get("schema", 0) or 0),
            tool_version=str(data.get("tool_version", "")),
            created_at_utc=str(data.get("created_at_utc", "")),
            created_at_local=str(data.get("created_at_local", "")),
            hostname=str(source.get("hostname", "")),
            player_name=str(source.get("player_name", "")),
            osu_path=str(source.get("osu_path", "")),
            osu_build=str(source.get("osu_build", "")),
            scores_db_version=int(scores_db.get("version", 0) or 0),
            scores_db_sha256=str(scores_db.get("sha256", "")),
            includes_replays=bool(data.get("includes_replays", False)),
            score_count=int(counts.get("scores", 0) or 0),
            beatmap_count=int(counts.get("beatmaps", 0) or 0),
            replay_count=int(counts.get("replays", 0) or 0),
            replay_bytes=int(counts.get("replay_bytes", 0) or 0),
            scope=str(data.get("scope", "all")),
            notes=str(data.get("notes", "")),
            beatmaps_with_set_id=int(counts.get("beatmaps_with_set_id", 0) or 0),
            has_beatmap_info=bool(data.get("has_beatmap_info", False)),
        )


@dataclass
class ExportResult:
    path: str
    score_count: int
    beatmap_count: int
    replay_count: int
    size_bytes: int
    includes_replays: bool


@dataclass
class LoadedPack:
    """读进内存的成绩包。"""

    root_dir: str
    manifest: Manifest
    db: ScoresDb
    replay_dir: Optional[str]
    jsonl_present: bool = False
    warnings: List[str] = field(default_factory=list)
    # v3：{md5: {artist, title, version, creator, mode, beatmap_id, beatmapset_id}}
    beatmap_info: Dict[str, Dict] = field(default_factory=dict)

    @property
    def replay_count(self) -> int:
        if not self.replay_dir or not os.path.isdir(self.replay_dir):
            return 0
        try:
            return sum(1 for name in os.listdir(self.replay_dir)
                       if name.lower().endswith(".osr"))
        except OSError:
            return 0

    @property
    def has_beatmap_info(self) -> bool:
        return bool(self.beatmap_info)

    def beatmap_info_for(self, md5: str) -> Optional[Dict]:
        return self.beatmap_info.get((md5 or "").lower())


# --------------------------------------------------------------------------- #
# 导出
# --------------------------------------------------------------------------- #
def _safe_name(text: str) -> str:
    """把玩家名/机器名里不能做文件名的字符换掉。"""
    invalid = '<>:"/\\|?*'
    cleaned = "".join("_" if ch in invalid else ch for ch in text).strip()
    cleaned = cleaned.strip(". ")
    return cleaned or "unknown"


def default_pack_name(player: str, when: Optional[time.struct_time] = None) -> str:
    when = when or time.localtime()
    host = ""
    try:
        host = socket.gethostname()
    except OSError:
        host = "PC"
    return "osu-scores-%s-%s-%s" % (
        _safe_name(player),
        _safe_name(host),
        time.strftime("%Y%m%d-%H%M%S", when),
    )


def export_pack(
    db: ScoresDb,
    scores: Sequence[Score],
    output_dir: str,
    pack_name: str,
    player_name: str = "",
    osu_path: str = "",
    osu_build: str = "",
    replay_dir: Optional[str] = None,
    include_replays: bool = False,
    scope: str = "all",
    v1_compat: bool = True,
    beatmap_index=None,
    progress=None,
    should_cancel=None,
) -> ExportResult:
    """把选中的成绩导出成一个 zip 成绩包。

    replay_dir:    源 osu! 的 Data\\r 目录；include_replays=False 时不复制任何回放
    v1_compat:     True 时把空的 extra_string 统一写成 0x00 形式，
                   让旧版 v1 工具也能读取这个成绩包（osu! 两种形式都认）
    beatmap_index: v3 新增。传 BeatmapIndex 时会把谱面名 + beatmapset 编号
                   写进 beatmaps.json，对端就能看懂缺失谱面是哪首歌。
                   不传也能正常导出，只是对端只看到 md5。
    progress(done, total, note) / should_cancel() 供界面用
    """
    if not scores:
        raise ValueError("没有选中任何成绩，无法导出。")

    os.makedirs(output_dir, exist_ok=True)
    final_path = os.path.join(output_dir, pack_name + ".zip")
    if os.path.exists(final_path):
        final_path = os.path.join(
            output_dir, "%s-%s.zip" % (pack_name, time.strftime("%H%M%S"))
        )

    staging = unique_temp_dir(tempfile.gettempdir(), "osu_pack_stage_")
    try:
        # 1) 构造「只含被选中成绩」的 scores.db
        groups: List = []
        order: Dict[str, int] = {}
        for score in scores:
            if should_cancel is not None and should_cancel():
                raise InterruptedError("用户取消了导出")
            position = order.get(score.beatmap_md5)
            if position is None:
                order[score.beatmap_md5] = len(groups)
                groups.append([score.beatmap_md5, [score]])
            else:
                groups[position][1].append(score)
        for _beatmap, items in groups:
            items.sort(key=lambda item: item.total_score, reverse=True)
        subset_db = ScoresDb(
            version=db.version,
            groups=[(beatmap_md5, items) for beatmap_md5, items in groups],
        )

        payload = build_scores_db(subset_db, empty_extra_as_null=v1_compat)
        db_path = os.path.join(staging, PACK_FILE_SCORES_DB)
        atomic_write_bytes(db_path, payload)

        # 2) scores.jsonl（人类可读）
        jsonl_path = os.path.join(staging, PACK_FILE_SCORES_JSONL)
        with open(jsonl_path, "w", encoding="utf-8") as handle:
            for score in scores:
                if should_cancel is not None and should_cancel():
                    raise InterruptedError("用户取消了导出")
                handle.write(json.dumps(score.to_dict(), ensure_ascii=False) + "\n")

        # 3) 回放
        replay_count = 0
        replay_bytes = 0
        if include_replays and replay_dir and os.path.isdir(replay_dir):
            replay_out = os.path.join(staging, PACK_DIR_REPLAYS)
            os.makedirs(replay_out, exist_ok=True)
            total = len(scores)
            for index, score in enumerate(scores, start=1):
                if should_cancel is not None and should_cancel():
                    raise InterruptedError("用户取消了导出")
                name = score.replay_filename
                source = os.path.join(replay_dir, name)
                if not os.path.isfile(source):
                    continue
                try:
                    shutil.copy2(source, os.path.join(replay_out, name))
                    replay_count += 1
                    replay_bytes += os.path.getsize(source)
                except OSError:
                    continue
                if progress is not None and (index % 20 == 0 or index == total):
                    progress(index, total, name)

        # 3.5) beatmaps.json —— v3 核心新增
        # 记录每个谱面的曲名、难度名、beatmapset 编号，
        # 这样对端即使没装这个谱面，也能看懂是哪首歌并直接跳官网下载。
        beatmap_info: Dict[str, Dict] = {}
        if beatmap_index is not None:
            wanted = []
            for _beatmap_md5, items in groups:
                wanted.append(_beatmap_md5)
            beatmap_info = beatmap_index.export_subset(wanted)
        with_set_id = sum(
            1 for info in beatmap_info.values() if int(info.get("beatmapset_id") or 0) > 0
        )
        if beatmap_info:
            beatmaps_path = os.path.join(staging, PACK_FILE_BEATMAPS)
            with open(beatmaps_path, "w", encoding="utf-8") as handle:
                json.dump(
                    {"version": 1, "beatmaps": beatmap_info},
                    handle, ensure_ascii=False, indent=1, sort_keys=True,
                )

        # 4) manifest
        sha256 = hashlib.sha256(payload).hexdigest()
        now_utc = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        now_local = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        manifest = Manifest(
            created_at_utc=now_utc,
            created_at_local=now_local,
            hostname=socket.gethostname() if hasattr(socket, "gethostname") else "",
            player_name=player_name,
            osu_path=osu_path,
            osu_build=osu_build,
            scores_db_version=subset_db.version,
            scores_db_sha256=sha256,
            includes_replays=bool(replay_count),
            score_count=len(scores),
            beatmap_count=len(groups),
            replay_count=replay_count,
            replay_bytes=replay_bytes,
            scope=scope,
            notes=("v1-compatible empty-string encoding"
                   if v1_compat else "native string encoding"),
            beatmaps_with_set_id=with_set_id,
            has_beatmap_info=bool(beatmap_info),
        )
        with open(os.path.join(staging, PACK_FILE_MANIFEST), "w", encoding="utf-8") as handle:
            json.dump(manifest.to_dict(), handle, ensure_ascii=False, indent=2)

        # 5) 打包（先写临时 zip 再改名，避免中断留下半个文件）
        if should_cancel is not None and should_cancel():
            raise InterruptedError("用户取消了导出")
        tmp_zip = final_path + ".part"
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for name in sorted(os.listdir(staging)):
                full = os.path.join(staging, name)
                if os.path.isdir(full):
                    for inner in sorted(os.listdir(full)):
                        archive.write(
                            os.path.join(full, inner),
                            arcname="%s/%s/%s" % (pack_name, name, inner),
                        )
                else:
                    archive.write(full, arcname="%s/%s" % (pack_name, name))
        os.replace(tmp_zip, final_path)

        return ExportResult(
            path=final_path,
            score_count=len(scores),
            beatmap_count=len(groups),
            replay_count=replay_count,
            size_bytes=os.path.getsize(final_path),
            includes_replays=bool(replay_count),
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def pack_is_zip(path: str) -> bool:
    return os.path.isfile(path) and path.lower().endswith(".zip")


def extract_pack(zip_path: str, work_dir: Optional[str] = None) -> str:
    """把 zip 解压到临时目录，返回解压后的「包根目录」。

    zip 里可能多一层外层文件夹，这里自动往下找到含 manifest.json 的那一层。
    """
    if work_dir is None:
        work_dir = unique_temp_dir(tempfile.gettempdir(), "osu_pack_import_")
    else:
        os.makedirs(work_dir, exist_ok=True)

    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.namelist():
            # 防 zip slip：拒绝绝对路径与 ..
            normalized = os.path.normpath(member)
            if normalized.startswith("..") or os.path.isabs(normalized):
                raise ValueError("成绩包内含非法路径：%s" % member)
        archive.extractall(work_dir)

    return _find_pack_root(work_dir)


def _find_pack_root(root: str) -> str:
    """从解压目录往下找到真正含 manifest.json 的目录（最多 3 层）。"""
    if os.path.isfile(os.path.join(root, PACK_FILE_MANIFEST)):
        return root
    if os.path.isfile(os.path.join(root, PACK_FILE_SCORES_DB)):
        return root
    current = [root]
    for _depth in range(3):
        next_level: List[str] = []
        for folder in current:
            try:
                entries = os.listdir(folder)
            except OSError:
                continue
            for name in entries:
                full = os.path.join(folder, name)
                if not os.path.isdir(full):
                    continue
                if (os.path.isfile(os.path.join(full, PACK_FILE_MANIFEST))
                        or os.path.isfile(os.path.join(full, PACK_FILE_SCORES_DB))):
                    return full
                next_level.append(full)
        current = next_level
        if not current:
            break
    raise ValueError("在这个目录里找不到 manifest.json 或 scores.db，看起来不是成绩包。\n目录：%s" % root)


def load_pack(root_dir: str) -> LoadedPack:
    """读取一个已解压的成绩包目录。"""
    root = _find_pack_root(root_dir)
    warnings: List[str] = []

    manifest_path = os.path.join(root, PACK_FILE_MANIFEST)
    manifest = Manifest()
    if os.path.isfile(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as handle:
                manifest = Manifest.from_dict(json.load(handle))
        except (OSError, ValueError) as exc:
            warnings.append("manifest.json 读取失败，已忽略：%s" % exc)
    else:
        warnings.append("成绩包里没有 manifest.json，将直接从 scores.db 推断信息。")

    if manifest.schema and manifest.schema > SCHEMA_VERSION:
        warnings.append(
            "成绩包格式版本（%d）比本工具（%d）新，可能有不兼容字段。"
            % (manifest.schema, SCHEMA_VERSION)
        )

    db_path = os.path.join(root, PACK_FILE_SCORES_DB)
    if not os.path.isfile(db_path):
        raise FileNotFoundError("成绩包里找不到 scores.db：%s" % db_path)

    with open(db_path, "rb") as handle:
        raw = handle.read()

    if manifest.scores_db_sha256:
        actual = hashlib.sha256(raw).hexdigest()
        if actual != manifest.scores_db_sha256:
            warnings.append("scores.db 的 sha256 与 manifest 记录不一致，文件可能被改动过。")

    db = parse_scores_db(raw)

    if manifest.score_count and manifest.score_count != db.score_count():
        warnings.append(
            "manifest 记录 %d 条成绩，实际解析到 %d 条。"
            % (manifest.score_count, db.score_count())
        )

    replay_dir = os.path.join(root, PACK_DIR_REPLAYS)
    replay_dir_value: Optional[str] = replay_dir if os.path.isdir(replay_dir) else None

    # ---- v3：读 beatmaps.json（旧包没有这个文件，静默跳过） ------------ #
    beatmap_info: Dict[str, Dict] = {}
    beatmaps_path = os.path.join(root, PACK_FILE_BEATMAPS)
    if os.path.isfile(beatmaps_path):
        try:
            with open(beatmaps_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            raw_info = payload.get("beatmaps") if isinstance(payload, dict) else None
            if isinstance(raw_info, dict):
                for md5, info in raw_info.items():
                    if isinstance(md5, str) and len(md5) == 32 and isinstance(info, dict):
                        beatmap_info[md5.lower()] = info
        except (OSError, ValueError) as exc:
            warnings.append("beatmaps.json 读取失败，缺失谱面将只显示 md5：%s" % exc)
    elif manifest.has_beatmap_info:
        warnings.append(
            "manifest 声明含谱面信息，但包里找不到 beatmaps.json（可能被删改过）。"
        )

    if not beatmap_info:
        # 旧版 v1/v2 的包：本来就没有谱面信息，给个温和提示而不是报错
        warnings.append(
            "这个成绩包由旧版工具导出，不含谱面名称/编号。"
            "缺失谱面会只显示 md5，可以用界面上的「联网查询缺失谱面」补全。"
        )

    return LoadedPack(
        root_dir=root,
        manifest=manifest,
        db=db,
        replay_dir=replay_dir_value,
        jsonl_present=os.path.isfile(os.path.join(root, PACK_FILE_SCORES_JSONL)),
        warnings=warnings,
        beatmap_info=beatmap_info,
    )


def cleanup_extracted(root_dir: str) -> None:
    """删除解压用的临时目录（导入完成后调用）。"""
    if not root_dir:
        return
    if not os.path.isdir(root_dir):
        return
    # 只删我们自己建的临时目录，防止误删用户目录
    marker = os.path.basename(os.path.normpath(root_dir)).lower()
    parent = os.path.basename(os.path.dirname(os.path.normpath(root_dir))).lower()
    if not marker.startswith("osu_pack_import_") and not parent.startswith("osu_pack_import_"):
        return
    shutil.rmtree(root_dir, ignore_errors=True)


def pack_size_text(size: int) -> str:
    if size < 1024:
        return "%d B" % size
    if size < 1024 * 1024:
        return "%.1f KB" % (size / 1024.0)
    return "%.1f MB" % (size / (1024.0 * 1024.0))


def pack_summary(pack: LoadedPack) -> str:
    """给界面用的来源摘要。"""
    manifest = pack.manifest
    parts = []
    if manifest.hostname:
        parts.append("来自 %s" % manifest.hostname)
    if manifest.player_name:
        parts.append("玩家 %s" % manifest.player_name)
    if manifest.created_at_local:
        parts.append("导出于 %s" % manifest.created_at_local)
    parts.append("%d 条成绩 / %d 个谱面" % (pack.db.score_count(), pack.db.beatmap_count()))
    parts.append("含回放 %d 个" % pack.replay_count if pack.replay_count else "不含回放")
    return " · ".join(parts)
