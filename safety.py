# -*- coding: utf-8 -*-
"""安全层：进程检测、备份、原子写、回滚。

这个模块是唯一会动「用户原始文件」的地方，所有写操作都必须走这里，
不允许别处直接 open(..., "wb") 去覆盖 scores.db。

设计要点：
    * 写之前一定先备份，并且用 md5 校验备份与源文件一致；
    * 写入走「同目录临时文件 + fsync + os.replace」，避免写一半断电；
    * 任何一步失败都要能回到原状态，且原始文件不被动过。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import List, Optional

__all__ = [
    "OsuProcessState",
    "check_osu_running",
    "file_md5",
    "scores_db_path",
    "replay_dir_path",
    "backup_dir_path",
    "BackupInfo",
    "backup_scores_db",
    "list_backups",
    "restore_backup",
    "atomic_write_bytes",
    "unique_temp_dir",
    "probe_writable",
    "read_osu_build",
    "find_osu_folder",
    "OsuFolderProbe",
]

# 进程状态三态：检测不出来时不能假装「没在运行」
OsuProcessState = str  # "running" / "not_running" / "unknown"

_OSU_EXE = "osu!.exe"

# 自动探测时优先尝试的路径（按经验排序）
_COMMON_OSU_PATHS = (
    r"C:\osu!",
    r"D:\osu!",
    r"E:\osu!",
    r"%LOCALAPPDATA%\osu!",
    r"%PROGRAMFILES%\osu!",
    r"%PROGRAMFILES(X86)%\osu!",
)


# --------------------------------------------------------------------------- #
# 路径
# --------------------------------------------------------------------------- #
def scores_db_path(osu_folder: str) -> str:
    return os.path.join(osu_folder, "scores.db")


def replay_dir_path(osu_folder: str) -> str:
    return os.path.join(osu_folder, "Data", "r")


def backup_dir_path(osu_folder: str) -> str:
    return os.path.join(osu_folder, "backups", "score-sync")


# --------------------------------------------------------------------------- #
# 进程检测
# --------------------------------------------------------------------------- #
def check_osu_running() -> str:
    """检测 osu!.exe 是否在运行。

    返回 "running" / "not_running" / "unknown"。
    宁可返回 unknown（界面据此阻止写入并要求用户手动确认），
    也不要误判成 not_running 从而在游戏运行时覆盖 scores.db。

    注意：这里刻意把 tasklist 的输出重定向到临时文件而不是管道，
    避免某些受限环境（沙箱/安全软件）下管道不可用导致检测失败。
    """
    if os.name != "nt":
        return "unknown"

    handle = None
    tmp_path = None
    try:
        temp_root = tempfile.gettempdir()
        for attempt in range(50):
            candidate = os.path.join(
                temp_root, "osu_proc_%d_%d.txt" % (os.getpid(), attempt)
            )
            try:
                handle = open(candidate, "x", encoding="utf-8", errors="replace")
            except FileExistsError:
                continue
            tmp_path = candidate
            break
        if handle is None:
            return "unknown"

        completed = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq %s" % _OSU_EXE, "/FO", "CSV", "/NH"],
            stdout=handle,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        handle.close()
        handle = None
        if completed.returncode != 0:
            return "unknown"
        with open(tmp_path, "r", encoding="utf-8", errors="replace") as reader:
            text = reader.read().lower()
    except (OSError, subprocess.SubprocessError, ValueError):
        return "unknown"
    finally:
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    if _OSU_EXE in text:
        return "running"
    # tasklist 没找到进程时输出「信息: 没有运行的任务...」，不含 exe 名
    if "osu" in text and "没有" not in text and "no tasks" not in text:
        # 有 osu 字样但又没匹配到 exe 名，保守起见当作未知
        return "unknown"
    return "not_running"


# --------------------------------------------------------------------------- #
# 杂项
# --------------------------------------------------------------------------- #
def file_md5(path: str) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def read_osu_build(osu_folder: str) -> str:
    """读取 osu! 构建号（如 b20261118.1），读不到返回空串。

    构建号只存在于 osu!.<用户名>.cfg 的 LastVersion 键里。
    该文件同时含账号密码，所以这里刻意「逐行只匹配 LastVersion」，
    其余内容既不读入内存也不向外传递，绝不碰 Username/Password。
    """
    candidates = ["osu!.cfg"]
    try:
        for name in os.listdir(osu_folder):
            if name.startswith("osu!.") and name.endswith(".cfg"):
                candidates.append(name)
    except OSError:
        pass

    for name in candidates:
        path = os.path.join(osu_folder, name)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    key, sep, value = line.partition("=")
                    if sep and key.strip() == "LastVersion":
                        return value.strip()
        except OSError:
            continue
    return ""


def probe_writable(directory: str) -> Optional[str]:
    """检查目录是否可写。可写返回 None，否则返回人类可读的原因。"""
    if not os.path.isdir(directory):
        return "目录不存在：%s" % directory
    probe = os.path.join(directory, ".score_sync_write_test.tmp")
    try:
        with open(probe, "wb") as handle:
            handle.write(b"ok")
        os.unlink(probe)
    except OSError as exc:
        return "目录不可写（%s）。如果 osu! 装在 Program Files 下，请用管理员身份运行本工具。" % exc
    return None


def atomic_write_bytes(path: str, data: bytes) -> None:
    """原子写入：同目录临时文件 -> fsync -> os.replace。

    刻意不用 tempfile.mkstemp：
        1) os.replace 要求临时文件与目标在同一卷，直接建在同目录最稳；
        2) 部分受限环境（沙箱/安全软件）下 mkstemp 会卡住或拒绝写入。
    用 open(..., "xb") 独占创建，天然避免覆盖已有文件。
    """
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)

    base = os.path.basename(path)
    tmp_path = None
    for attempt in range(100):
        candidate = os.path.join(directory, ".%s.%d.%d.tmp" % (base, os.getpid(), attempt))
        try:
            handle = open(candidate, "xb")
        except FileExistsError:
            continue
        tmp_path = candidate
        try:
            with handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        break

    if tmp_path is None:
        raise OSError("无法在 %s 下创建临时文件（同名冲突过多）" % directory)

    try:
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def unique_temp_dir(parent: str, prefix: str) -> str:
    """在 parent 下建一个唯一目录并返回路径。

    不用 tempfile.mkdtemp：它建出的目录权限是 0o700，
    在部分受限环境下会导致后续无法写入。
    """
    os.makedirs(parent, exist_ok=True)
    for attempt in range(1000):
        name = "%s%d_%d" % (prefix, os.getpid(), attempt)
        candidate = os.path.join(parent, name)
        try:
            os.mkdir(candidate)
            return candidate
        except FileExistsError:
            continue
    raise OSError("无法在 %s 下创建临时目录" % parent)


# --------------------------------------------------------------------------- #
# 备份 / 回滚
# --------------------------------------------------------------------------- #
@dataclass
class BackupInfo:
    path: str
    created_at: float
    size: int
    md5: str

    @property
    def created_text(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.created_at))

    @property
    def size_text(self) -> str:
        if self.size < 1024:
            return "%d B" % self.size
        if self.size < 1024 * 1024:
            return "%.1f KB" % (self.size / 1024.0)
        return "%.1f MB" % (self.size / (1024.0 * 1024.0))


def backup_scores_db(osu_folder: str) -> str:
    """备份 scores.db 到 <osu>/backups/score-sync/ 并校验 md5。

    返回备份文件路径。校验失败会抛 RuntimeError，调用方必须中止后续写入。
    """
    source = scores_db_path(osu_folder)
    if not os.path.isfile(source):
        raise FileNotFoundError("找不到 scores.db：%s" % source)

    directory = backup_dir_path(osu_folder)
    os.makedirs(directory, exist_ok=True)

    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    target = os.path.join(directory, "scores.db.%s.bak" % stamp)
    counter = 1
    while os.path.exists(target):
        target = os.path.join(directory, "scores.db.%s-%d.bak" % (stamp, counter))
        counter += 1

    source_md5 = file_md5(source)
    shutil.copy2(source, target)
    if file_md5(target) != source_md5:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise RuntimeError("备份校验失败（备份文件与源文件 md5 不一致），已中止，原文件未改动。")
    return target


def list_backups(osu_folder: str) -> List[BackupInfo]:
    directory = backup_dir_path(osu_folder)
    if not os.path.isdir(directory):
        return []
    items: List[BackupInfo] = []
    for name in os.listdir(directory):
        if not name.endswith(".bak"):
            continue
        full = os.path.join(directory, name)
        try:
            stat = os.stat(full)
        except OSError:
            continue
        try:
            md5 = file_md5(full)
        except OSError:
            md5 = ""
        items.append(
            BackupInfo(path=full, created_at=stat.st_mtime, size=stat.st_size, md5=md5)
        )
    items.sort(key=lambda item: item.created_at, reverse=True)
    return items


def restore_backup(osu_folder: str, backup_path: str) -> str:
    """把备份还原成 scores.db。

    还原前会先把「当前的 scores.db」再备份一份（安全网），
    然后原子写入，最后校验结果 md5 与备份一致。
    返回「还原前自动生成的备份」路径。
    """
    if not os.path.isfile(backup_path):
        raise FileNotFoundError("备份文件不存在：%s" % backup_path)

    # 还原同样是写 scores.db：游戏运行时写入会被它退出时覆盖掉
    if check_osu_running() == "running":
        raise RuntimeError("osu! 正在运行，请先完全退出游戏再还原（游戏退出时会重写 scores.db）。")

    target = scores_db_path(osu_folder)
    safety_backup = ""
    if os.path.isfile(target):
        safety_backup = backup_scores_db(osu_folder)

    expected_md5 = file_md5(backup_path)
    with open(backup_path, "rb") as handle:
        data = handle.read()
    atomic_write_bytes(target, data)

    if file_md5(target) != expected_md5:
        raise RuntimeError(
            "还原后校验失败：scores.db 的 md5 与备份不一致。"
            + ("已自动生成还原前备份：%s" % safety_backup if safety_backup else "")
        )
    return safety_backup


# --------------------------------------------------------------------------- #
# osu! 文件夹自动探测
# --------------------------------------------------------------------------- #
@dataclass
class OsuFolderProbe:
    folder: str
    scores_db: bool
    replay_dir: bool
    replay_count: int
    note: str


def _candidate_from_registry() -> List[str]:
    """从 osu! 协议注册表里找安装路径。"""
    if os.name != "nt":
        return []
    try:
        import winreg  # noqa: WPS433  (仅 Windows)
    except ImportError:
        return []

    candidates: List[str] = []
    keys = (
        (winreg.HKEY_CLASSES_ROOT, r"osu\shell\open\command"),
        (winreg.HKEY_CURRENT_USER, r"Software\Classes\osu\shell\open\command"),
    )
    for root, subkey in keys:
        try:
            with winreg.OpenKey(root, subkey) as handle:
                value, _kind = winreg.QueryValueEx(handle, "")
        except OSError:
            continue
        if not isinstance(value, str):
            continue
        # 形如: "C:\osu!\osu!.exe" "%1"
        cleaned = value.strip()
        if cleaned.startswith('"'):
            end = cleaned.find('"', 1)
            if end > 0:
                cleaned = cleaned[1:end]
        else:
            cleaned = cleaned.split(" ")[0]
        folder = os.path.dirname(cleaned)
        if folder:
            candidates.append(folder)
    return candidates


def find_osu_folder(extra_candidates: Optional[List[str]] = None) -> List[OsuFolderProbe]:
    """返回探测到的、看起来像 osu! 安装目录的路径列表（按可信度排序）。

    extra_candidates: 用户手动提供过的路径（例如刚拖进来的 osu!.exe）。
    """
    seen = set()
    ordered: List[str] = []

    def push(folder: Optional[str]) -> None:
        if not folder:
            return
        normalized = os.path.normpath(os.path.abspath(folder))
        key = normalized.lower()
        if key in seen:
            return
        seen.add(key)
        ordered.append(normalized)

    for folder in extra_candidates or []:
        if os.path.isfile(folder) and folder.lower().endswith("osu!.exe"):
            push(os.path.dirname(folder))
        else:
            push(folder)

    for folder in _candidate_from_registry():
        push(folder)

    for raw in _COMMON_OSU_PATHS:
        expanded = os.path.expandvars(raw)
        if "%" in expanded:  # 环境变量不存在时跳过
            continue
        push(expanded)

    results: List[OsuFolderProbe] = []
    for folder in ordered:
        if not os.path.isdir(folder):
            continue
        has_db = os.path.isfile(scores_db_path(folder))
        replay_dir = replay_dir_path(folder)
        has_replay = os.path.isdir(replay_dir)
        count = 0
        if has_replay:
            try:
                count = sum(1 for name in os.listdir(replay_dir)
                            if name.lower().endswith(".osr"))
            except OSError:
                count = 0
        # 至少要像 osu! 目录：有 scores.db，或者有 osu!.exe
        looks_like = has_db or os.path.isfile(os.path.join(folder, _OSU_EXE))
        if not looks_like:
            continue
        note = []
        if not has_db:
            note.append("缺少 scores.db")
        if not has_replay:
            note.append("缺少 Data\\r 回放目录")
        results.append(
            OsuFolderProbe(
                folder=folder,
                scores_db=has_db,
                replay_dir=has_replay,
                replay_count=count,
                note="；".join(note),
            )
        )

    # 有 scores.db 的排前面
    results.sort(key=lambda item: (not item.scores_db, -item.replay_count))
    return results
