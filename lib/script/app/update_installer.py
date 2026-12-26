"""退出主程序后覆盖安装更新包并重新启动桌宠。"""

from __future__ import annotations

import hashlib
import io
import json
import lzma
import os
import shutil
import stat
import subprocess
import struct
import tempfile
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from config.user_storage_paths import get_user_state_dir
from lib.core.logger import get_logger
from lib.script.app.restart import (
    _detached_kwargs,
)
from lib.script.app.update_paths import canonical_path

# Keep this protocol in sync with scripts/build_offline_installer.py and the
# native installer.  The trailer lets the updater validate a downloaded EXE
# without trusting a filename or loading the complete payload into memory.
OFFLINE_INSTALLER_MAGIC = b"FSV-OFFLINE-PAYLOAD-2"
OFFLINE_INSTALLER_TRAILER_FORMAT = "<24sQ32s"
OFFLINE_INSTALLER_TRAILER_SIZE = struct.calcsize(OFFLINE_INSTALLER_TRAILER_FORMAT)

# 在线资源包与离线安装器共用同一套 LZMA2 分片布局（构建方见
# scripts/build_offline_installer.py，原生解码方见
# installer/windows/src/zip_extract.h）。LTS1.0.7pre4 起应用内更新器同时读分片
# 归档和旧的普通 Deflate ZIP：在线资源包先继续发布 Deflate 版本作为切换缓冲，
# 等所有在用客户端都能读分片后再由构建脚本改用分片布局。
RESOURCE_ARCHIVE_MARKER = ".fsv-install-root"
UPDATER_EXE_NAME = "FSVUpdater.exe"
RESOURCE_SHARD_INDEX_NAME = ".fsv-shard-index.bin"
RESOURCE_SHARD_NAME_PREFIX = ".fsv-shard-"
RESOURCE_SHARD_NAME_SUFFIX = ".fsvlzma"
RESOURCE_SHARD_INDEX_ROW_FORMAT = struct.Struct("<IQQ")
RESOURCE_SHARD_DICT_SIZE = 64 << 20
RESOURCE_SHARD_FILTERS = (
    {"id": lzma.FILTER_LZMA2, "dict_size": RESOURCE_SHARD_DICT_SIZE},
)
_RESOURCE_SHARD_READ_SIZE = 1 << 20

# 覆盖安装时被扫盘、杀毒或索引进程短暂占住的目标文件不立刻判失败：先把能替换的
# 全部替换掉，被占用的记下来最后回头重试（``RESOURCE_OVERLAY_ATTEMPTS`` 次、
# 间隔 ``RESOURCE_OVERLAY_RETRY_DELAY`` 秒），仍然失败的登记为待补装项。
RESOURCE_OVERLAY_ATTEMPTS = 4
RESOURCE_OVERLAY_RETRY_DELAY = 0.5
# 覆盖前比对同名文件用的读数块大小：只在大小对不上、或补装校验需要确证时才真的读内容。
_OVERLAY_COMPARE_SIZE = 1 << 20
# 覆盖阶段的落盘并行度：单个文件的拷贝是纯 IO 等待，串行跑会把资源包覆盖拖成主要瓶颈。
# 线程池只负责发起拷贝，真正的写入仍然由系统完成，因此这里按固定上限取够用即可，
# 不跟随 CPU 核数（核多不代表磁盘能吞下更多并发写）。
RESOURCE_OVERLAY_COPY_WORKERS = 8

# 一次资源包覆盖里没能替换掉的少数文件（基本只有桌宠自己加载中的模块）会搬到用户根的
# 待补装目录，由下次启动时最先执行的 ``apply_pending_overlay`` 补上：那时桌宠还没加载
# 这些模块，文件已经可以替换，模块与它依赖的 DLL 也就不会被换出半个版本。
PENDING_OVERLAY_VERSION = 1
PENDING_OVERLAY_DIR_NAME = "update-pending-overlay"
PENDING_OVERLAY_MANIFEST_NAME = "manifest.json"
PENDING_OVERLAY_FILES_NAME = "files"

# 校验过的离线安装器按「路径 + 大小 + mtime」缓存：一次更新里安装器会被校验两遍
# （下载后交接前、真正启动前），第二遍必须零成本。
_INSTALLER_CACHE: dict[tuple[str, int, int], OfflineInstallerInfo] = {}


@dataclass(frozen=True)
class OfflineInstallerInfo:
    path: Path
    archive_offset: int
    archive_size: int
    archive_sha256: str


@dataclass(frozen=True)
class OverlayOutcome:
    """资源包覆盖安装的结果。

    ``locked`` 是被占用、没能替换的相对路径；``staging`` 仍保留解压结果，交给
    ``defer_overlay_leftovers`` 搬进待补装目录，没有待补装项时为 None。
    """

    locked: tuple[str, ...] = ()
    staging: Path | None = None
    target_root: Path | None = None


class _BoundedFile:
    """A seekable view over the appended ZIP portion of an installer."""

    def __init__(self, handle: io.BufferedReader, start: int, size: int) -> None:
        self._handle = handle
        self._start = int(start)
        self._size = int(size)
        self._position = 0

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            position = int(offset)
        elif whence == io.SEEK_CUR:
            position = self._position + int(offset)
        elif whence == io.SEEK_END:
            position = self._size + int(offset)
        else:
            raise ValueError("invalid whence")
        if position < 0:
            raise ValueError("negative seek position")
        self._position = min(position, self._size)
        self._handle.seek(self._start + self._position, io.SEEK_SET)
        return self._position

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = self._size - self._position
        size = min(int(size), self._size - self._position)
        if size <= 0:
            return b""
        self._handle.seek(self._start + self._position, io.SEEK_SET)
        data = self._handle.read(size)
        self._position += len(data)
        return data

    def close(self) -> None:
        # ZipFile must not close the parent handle; the parent owns it.
        return None

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True


def _read_offline_installer_trailer(path: Path) -> OfflineInstallerInfo:
    installer = Path(path).resolve()
    if not installer.is_file():
        raise ValueError("离线安装器不存在")
    file_size = installer.stat().st_size
    if file_size < OFFLINE_INSTALLER_TRAILER_SIZE + 2:
        raise ValueError("离线安装器文件不完整")
    with installer.open("rb") as handle:
        if handle.read(2) != b"MZ":
            raise ValueError("下载文件不是 Windows 安装器")
        handle.seek(-OFFLINE_INSTALLER_TRAILER_SIZE, io.SEEK_END)
        raw = handle.read(OFFLINE_INSTALLER_TRAILER_SIZE)
    try:
        magic, archive_size, expected_hash = struct.unpack(
            OFFLINE_INSTALLER_TRAILER_FORMAT, raw
        )
    except struct.error as exc:
        raise ValueError("离线安装器尾记录无效") from exc
    if magic.rstrip(b"\0") != OFFLINE_INSTALLER_MAGIC:
        raise ValueError("离线安装器版本不受支持")
    if archive_size <= 0 or archive_size > file_size - OFFLINE_INSTALLER_TRAILER_SIZE:
        raise ValueError("离线安装器内置归档长度无效")
    archive_offset = file_size - OFFLINE_INSTALLER_TRAILER_SIZE - archive_size
    return OfflineInstallerInfo(
        path=installer,
        archive_offset=archive_offset,
        archive_size=archive_size,
        archive_sha256=expected_hash.hex(),
    )


def _installer_cache_key(installer: Path) -> tuple[str, int, int]:
    stat = installer.stat()
    return (str(installer), int(stat.st_size), int(stat.st_mtime_ns))


def clear_update_installer_cache() -> None:
    """清空安装器校验缓存（测试改写同一个文件时使用）。"""
    _INSTALLER_CACHE.clear()


def _hash_file_range(path: Path, offset: int, size: int) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        handle.seek(offset)
        remaining = int(size)
        while remaining:
            chunk = handle.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ValueError("离线安装器内置归档提前结束")
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def validate_update_installer(
    installer_path: Path, *, verify_payload: bool = False
) -> OfflineInstallerInfo:
    """校验离线安装器，并返回它的 PE 尾记录。

    更新链路的完整性只认一个哈希：发布清单里的 SHA-256，它在下载时随流算出（见
    ``UpdateManager._download_url``）。清单缺哈希时 ``UpdateManager`` 直接拒绝安装，
    不再退化成「自己验自己」，因此生产路径都走默认值：只读尾部记录 + 检查 ZIP 目录。
    ``verify_payload`` 是给本地工具与测试用的显式深校验开关，它会把内置归档重算一遍
    SHA-256 来确认尾部记录自洽，代价是整份 payload 要读一次。

    ZIP 目录这里只做结构与路径检查，不再调 ``testzip()``：那会把几百兆 payload
    整份解压并逐条算 CRC-32，是整个更新流程里最卡的一步，而真正落盘的解压由原生
    安装器完成。校验结果按“路径 + 大小 + mtime”缓存，同一次更新里安装器被校验
    两遍（交接前、启动前）不会重复读盘。
    """
    installer = Path(installer_path).resolve()
    if not installer.is_file():
        raise ValueError("离线安装器不存在")
    key = _installer_cache_key(installer)
    cached = _INSTALLER_CACHE.get(key)
    if cached is not None:
        return cached
    info = _read_offline_installer_trailer(installer)
    if verify_payload and _hash_file_range(
        info.path, info.archive_offset, info.archive_size
    ).casefold() != info.archive_sha256.casefold():
        raise ValueError("离线安装器内置归档 SHA-256 校验失败")

    # 通过有界文件视图校验 ZIP 目录。原生安装器会在真正解压时做最终检查，这里提前
    # 拒绝畸形下载，好在退出桌宠之前给出可操作的错误。
    try:
        with info.path.open("rb") as handle:
            bounded = _BoundedFile(handle, info.archive_offset, info.archive_size)
            with zipfile.ZipFile(bounded, "r") as bundle:
                members = bundle.infolist()
                if not members:
                    raise ValueError("离线安装器内置归档为空")
                for member in members:
                    normalized = str(member.filename or "").replace("\\", "/")
                    member_path = Path(normalized)
                    if member_path.is_absolute() or ".." in member_path.parts:
                        raise ValueError(f"离线安装器包含不安全路径：{member.filename}")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"离线安装器内置归档不是有效 ZIP：{exc}") from exc
    _INSTALLER_CACHE[key] = info
    return info


def extract_update_installer_bundle(bundle_path: Path, destination: Path) -> Path:
    """Extract the single native installer from an outer distribution ZIP."""
    bundle = Path(bundle_path).resolve()
    target_root = Path(destination).resolve()
    if not bundle.is_file():
        raise ValueError("更新安装器压缩包不存在")
    try:
        with zipfile.ZipFile(bundle, "r") as archive:
            members = [member for member in archive.infolist() if not member.is_dir()]
            if len(members) != 1:
                raise ValueError("更新安装器压缩包必须只包含一个文件")
            member = members[0]
            normalized = str(member.filename or "").replace("\\", "/")
            member_path = Path(normalized)
            if (
                not normalized
                or member_path.is_absolute()
                or ".." in member_path.parts
                or member_path.suffix.casefold() != ".exe"
            ):
                raise ValueError("更新安装器压缩包包含不安全或无效文件")
            target_root.mkdir(parents=True, exist_ok=True)
            target = target_root / member_path.name
            with archive.open(member, "r") as source, target.open("wb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
            return target
    except zipfile.BadZipFile as exc:
        raise ValueError(f"更新安装器压缩包不是有效 ZIP：{exc}") from exc


def install_resource_bundle(
    bundle_path: Path,
    project_root: Path,
    *,
    progress: Callable[[str], None] | None = None,
) -> OverlayOutcome:
    """Safely overlay a desktop/runtime resource ZIP onto an installation.

    LTS1.0.7pre4 起同时接受旧的普通 Deflate 资源包和新的 LZMA2 分片资源包：归档里
    带分片索引就走分片解码，否则回退到 ``zipfile`` 逐条解压。

    返回值列出「内容确实不同、但文件被占用而没能替换」的相对路径。调用方（
    ``UpdateManager.install_release``）会把它们登记成待补装项，而不是让整次更新失败：
    在线资源包里绝大多数文件与安装目录逐字节相同，剩下一两个被加载中的模块本来就要等
    桌宠重启才能换。
    """
    report = progress if callable(progress) else (lambda _message: None)
    bundle = Path(bundle_path).resolve()
    target_root = _installation_root(Path(project_root))
    staging = bundle.parent / f".fsv-resource-{os.getpid()}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        report("正在解压资源包…")
        with zipfile.ZipFile(bundle) as archive:
            _extract_resource_archive(archive, staging)
        marker = staging / RESOURCE_ARCHIVE_MARKER
        if not marker.is_file():
            raise ValueError("资源包缺少安装标记")
        report("正在覆盖安装文件…")
        locked = _overlay_staging(staging, target_root)
        if not locked:
            _cleanup_legacy_tokenizers(target_root, staging=staging)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if not locked:
        shutil.rmtree(staging, ignore_errors=True)
        return OverlayOutcome(target_root=target_root)
    return OverlayOutcome(
        locked=tuple(
            sorted(
                destination.relative_to(target_root).as_posix()
                for _, destination in locked
            )
        ),
        staging=staging,
        target_root=target_root,
    )


def _file_digest(path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(_OVERLAY_COMPARE_SIZE), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


# pre3 到 pre6V2 的资源包没有随安装保留文件清单。只认这些版本实际发布过的
# 文件，避免把用户自己装的扩展或未来重新使用相同文件名的版本当成残留。
_BUNDLED_SITE = Path("runtime/python311/Lib/site-packages")
_TOKENIZERS_PACKAGE = _BUNDLED_SITE / "tokenizers"
_OLD_TOKENIZERS_EXTENSION = Path("tokenizers/tokenizers.cp311-win_amd64.pyd")
_OLD_TOKENIZERS_INFO = Path("tokenizers-0.15.0.dist-info")
_OLD_TOKENIZERS_FILES = {
    _OLD_TOKENIZERS_EXTENSION: "3fb63822d703eab7bbd647ce8c7ce453e2e728e2f99a2b01b82dfb53260cfc28",
    _OLD_TOKENIZERS_INFO / "METADATA": "493fde92eb4bf9285ebc5a5120fa95b03d9f33930ff15adcb91ce473601900f9",
    _OLD_TOKENIZERS_INFO / "WHEEL": "f9c0885ea91d6a49aa7ce3d8fce23f7adda0dbd32d33192c47465be477b4d12b",
    _OLD_TOKENIZERS_INFO / "REQUESTED": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
}


def _plain_install_path(root: Path, relative: Path) -> bool:
    """只允许安装根内的普通文件和目录，逐级拒绝符号链接和 Windows 联接。"""
    path = root
    for part in relative.parts:
        path /= part
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        if (
            not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return False
    return True


def _has_install_marker(root: Path) -> bool:
    try:
        return (
            _plain_install_path(root, Path(RESOURCE_ARCHIVE_MARKER))
            and (root / RESOURCE_ARCHIVE_MARKER).read_bytes() == OFFLINE_INSTALLER_MAGIC + b"\n"
        )
    except OSError:
        return False


def _cleanup_legacy_tokenizers(root: Path, *, staging: Path | None = None) -> None:
    """旧更新器逐文件覆盖后，CPython 会优先加载遗留的 cp311 扩展。"""
    site = root / _BUNDLED_SITE
    new_extension = Path("tokenizers/tokenizers.pyd")
    decoders = Path("tokenizers/decoders/__init__.py")
    try:
        if not _has_install_marker(root):
            return
        if not any(
            _plain_install_path(root, _BUNDLED_SITE / item)
            for item in (_OLD_TOKENIZERS_EXTENSION, _OLD_TOKENIZERS_INFO)
        ):
            return
        incoming = staging / _BUNDLED_SITE if staging is not None else None
        if incoming is not None and (
            not (incoming / new_extension).is_file()
            or not (incoming / decoders).is_file()
            or (incoming / _OLD_TOKENIZERS_EXTENSION).exists()
        ):
            return
        if not all(_plain_install_path(root, _BUNDLED_SITE / item) for item in (new_extension, decoders)):
            return
        # 旧版单独安装或升级未完成时，不移除当前仍在用的扩展。
        if not (site / new_extension).is_file() or not (site / new_extension).stat().st_size:
            return
        if b"decoders.DecodeStream" not in (site / decoders).read_bytes():
            return
        for item, digest in _OLD_TOKENIZERS_FILES.items():
            path = site / item
            if incoming is not None and (incoming / item).exists():
                continue
            if _plain_install_path(root, _BUNDLED_SITE / item) and _file_digest(path) == digest:
                path.unlink()
                get_logger(__name__).info("已清理旧版运行库文件 %s", item)
        if _plain_install_path(root, _BUNDLED_SITE / _OLD_TOKENIZERS_INFO):
            directory = site / _OLD_TOKENIZERS_INFO
            if not any(directory.iterdir()):
                directory.rmdir()
    except OSError as exc:
        get_logger(__name__).warning("旧版 tokenizers 清理未完成，下次启动重试：%s", exc)


def _same_content(
    source: Path, destination: Path, size: int | None = None, *, strict: bool = False
) -> bool:
    """包内文件与安装目录里的同名文件是否相同。

    默认只比大小：文件字节的正确性已经由资源包的 SHA-256 兜住（见
    ``UpdateManager.install_release``），覆盖阶段再逐文件读两遍内容，会把
    「覆盖 17k 个文件」变成「读 2 x 733 MiB」，在装有实时防护的机器上实测慢一个数量级，
    而它并不能多证明什么。大小一致即认为无需替换，所以绝大多数文件连打开都不需要。

    ``strict=True`` 用于补装和决定清理行为的关键文件。大小相同但内容不同的
    配置或二进制不能跳过，否则可能丢失待补装的副本或保留旧的更新器。
    """
    try:
        if not destination.is_file():
            return False
        expected = source.stat().st_size if size is None else int(size)
        if destination.stat().st_size != expected:
            return False
    except OSError:
        return False
    if not strict:
        return True
    source_digest = _file_digest(source)
    return source_digest is not None and source_digest == _file_digest(destination)


def _overlay_one(source: Path | None, destination: Path) -> None:
    """执行一个覆盖动作：``source`` 为 None 时只补目录。"""
    if source is None:
        destination.mkdir(parents=True, exist_ok=True)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def _overlay_actions(
    actions: list[tuple[Path | None, Path]],
) -> list[tuple[Path | None, Path]]:
    """执行覆盖动作，只重试失败的那些；返回最终仍然失败的动作。

    拷贝并发发起：单个文件是纯 IO 等待，串行跑会把上千兆的覆盖拖成主要瓶颈。
    目录动作不走线程池——它必须排在文件之前，否则并发拷贝会互相抢着建父目录。
    """
    directories = [action for action in actions if action[0] is None]
    files = [action for action in actions if action[0] is not None]
    pending = files
    for attempt in range(RESOURCE_OVERLAY_ATTEMPTS):
        failed: list[tuple[Path | None, Path]] = []
        if attempt == 0:
            for action in directories:
                try:
                    _overlay_one(*action)
                except OSError:
                    failed.append(action)
        workers = min(RESOURCE_OVERLAY_COPY_WORKERS, len(pending)) or 1
        if len(pending) <= 1:
            for source, destination in pending:
                try:
                    _overlay_one(source, destination)
                except OSError:
                    failed.append((source, destination))
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(_overlay_one, source, destination): (source, destination)
                    for source, destination in pending
                }
                for future, action in futures.items():
                    try:
                        future.result()
                    except OSError:
                        failed.append(action)
        if not failed:
            return []
        pending = failed
        if attempt + 1 < RESOURCE_OVERLAY_ATTEMPTS:
            time.sleep(RESOURCE_OVERLAY_RETRY_DELAY)
    return pending


def _overlay_staging(
    staging: Path, target_root: Path
) -> list[tuple[Path | None, Path]]:
    """把 staging 的内容覆盖到安装目录，返回被占用、没能替换的文件。

    逐文件替换而不是整目录 ``copytree``，是为了让一个被占用的文件只跳过它自己，
    目录里其它文件照常更新。目录本身也走同一套重试，空的目录结构因此不会丢。
    通常跳过同名同大小的文件。更新器与 tokenizers 决定后续替换和旧文件清理是否
    可用，即便大小没变也要确认内容，避免留下旧二进制。
    """
    actions: list[tuple[Path | None, Path]] = []
    for source in sorted(staging.iterdir()):
        if source.name == RESOURCE_ARCHIVE_MARKER:
            continue
        destination = target_root / source.name
        if not source.is_dir():
            if not _same_content(source, destination):
                actions.append((source, destination))
            continue
        actions.append((None, destination))
        for item in sorted(source.rglob("*")):
            relative = item.relative_to(staging)
            if item.is_dir():
                actions.append((None, target_root / relative))
            else:
                strict = (
                    relative == Path("app") / UPDATER_EXE_NAME
                    or relative.is_relative_to(_TOKENIZERS_PACKAGE)
                )
                if not _same_content(item, target_root / relative, strict=strict):
                    actions.append((item, target_root / relative))
    return _overlay_actions(actions)



def _resource_archive_name(member: zipfile.ZipInfo) -> str:
    return str(member.filename or "").replace("\\", "/")


def _resource_member_path(name: str) -> Path:
    path = Path(name)
    if not name or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"资源包包含不安全路径：{name}")
    return path


def _is_resource_shard_name(name: str) -> bool:
    return name.startswith(RESOURCE_SHARD_NAME_PREFIX) and name.endswith(
        RESOURCE_SHARD_NAME_SUFFIX
    )


def _read_resource_shard_index(
    archive: zipfile.ZipFile,
) -> list[tuple[int, int, int]] | None:
    """按中央目录顺序返回 ``(分片号, 分片内偏移, 长度)``；普通 ZIP 返回 None。"""
    try:
        raw = archive.read(RESOURCE_SHARD_INDEX_NAME)
    except KeyError:
        return None
    if len(raw) < 4:
        raise ValueError("资源包分片索引不完整")
    count = struct.unpack_from("<I", raw, 0)[0]
    row_size = RESOURCE_SHARD_INDEX_ROW_FORMAT.size
    if len(raw) < 4 + count * row_size:
        raise ValueError("资源包分片索引不完整")
    return [
        RESOURCE_SHARD_INDEX_ROW_FORMAT.unpack_from(raw, 4 + index * row_size)
        for index in range(count)
    ]


class _ResourceShardReader:
    """把一条 raw LZMA2 分片流按需解码成有界大小的输出块。"""

    def __init__(
        self, stream: io.BufferedIOBase, *, chunk_size: int = _RESOURCE_SHARD_READ_SIZE
    ) -> None:
        self._stream = stream
        self._chunk_size = int(chunk_size)
        self._decompressor = lzma.LZMADecompressor(
            format=lzma.FORMAT_RAW, filters=RESOURCE_SHARD_FILTERS
        )
        self._buffer = b""
        self._input_done = False
        self.position = 0

    def _pump(self) -> bool:
        if self._decompressor.eof:
            return False
        if self._decompressor.needs_input:
            if self._input_done:
                return False
            chunk = self._stream.read(self._chunk_size)
            if not chunk:
                self._input_done = True
            data = self._decompressor.decompress(chunk, self._chunk_size)
        else:
            data = self._decompressor.decompress(b"", self._chunk_size)
        if not data:
            return False
        self._buffer += data
        return True

    def read(self, count: int) -> bytes:
        while len(self._buffer) < count:
            if not self._pump():
                break
        data = self._buffer[:count]
        self._buffer = self._buffer[count:]
        self.position += len(data)
        return data

    def skip_to(self, offset: int) -> bool:
        if offset < self.position:
            return False
        while self.position < offset:
            chunk = self.read(min(offset - self.position, self._chunk_size))
            if not chunk:
                return False
        return True

    def verify_complete(self) -> bool:
        """读到流结束标记，并在有多余解压数据时判定索引与归档不一致。"""
        while True:
            if self._decompressor.eof:
                return not self._buffer
            if self._buffer:
                return False
            if not self._pump():
                return False


def _extract_resource_shard_member(
    reader: _ResourceShardReader, target: Path, size: int
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    remaining = int(size)
    with target.open("wb") as output:
        while remaining > 0:
            chunk = reader.read(min(remaining, _RESOURCE_SHARD_READ_SIZE))
            if not chunk:
                raise ValueError("资源包分片数据不完整")
            output.write(chunk)
            remaining -= len(chunk)


def _extract_sharded_resource_archive(
    archive: zipfile.ZipFile,
    staging: Path,
    rows: list[tuple[int, int, int]],
) -> None:
    placeholders: list[tuple[zipfile.ZipInfo, str]] = []
    shard_names: set[str] = set()
    for member in archive.infolist():
        name = _resource_archive_name(member)
        if name == RESOURCE_SHARD_INDEX_NAME:
            continue
        if _is_resource_shard_name(name):
            shard_names.add(name)
            continue
        _resource_member_path(name)
        if member.is_dir() or name == RESOURCE_ARCHIVE_MARKER:
            archive.extract(member, staging)
            continue
        placeholders.append((member, name))
    if len(placeholders) != len(rows):
        raise ValueError("资源包分片索引与文件数量不一致")
    shards: dict[int, list[tuple[int, int, Path]]] = {}
    for (member, name), (shard, offset, size) in zip(placeholders, rows):
        if member.file_size not in (0, size):
            raise ValueError(f"资源包分片索引与文件大小不一致：{name}")
        target = staging / _resource_member_path(name)
        shards.setdefault(shard, []).append((offset, size, target))
    for shard in sorted(shards):
        shard_name = f"{RESOURCE_SHARD_NAME_PREFIX}{shard:03d}{RESOURCE_SHARD_NAME_SUFFIX}"
        if shard_name not in shard_names:
            raise ValueError(f"资源包缺少分片：{shard_name}")
        with archive.open(shard_name, "r") as stream:
            reader = _ResourceShardReader(stream)
            for offset, size, target in sorted(shards[shard]):
                if not reader.skip_to(offset):
                    raise ValueError(f"资源包分片偏移超出范围：{shard_name}")
                _extract_resource_shard_member(reader, target, size)
            if not reader.verify_complete():
                raise ValueError(f"资源包分片数据不完整：{shard_name}")


def _extract_resource_archive(archive: zipfile.ZipFile, staging: Path) -> None:
    """把资源包解到 staging；分片归档与旧的 Deflate 归档走不同路径。"""
    rows = _read_resource_shard_index(archive)
    if rows is None:
        for member in archive.infolist():
            _resource_member_path(_resource_archive_name(member))
            archive.extract(member, staging)
        return
    _extract_sharded_resource_archive(archive, staging, rows)


_PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _installation_root(project_root: Path) -> Path:
    """Resolve the directory selected by the native installer.

    A packaged process runs from ``<install>/app`` while a source checkout
    runs from the repository root.  Keep both forms deterministic and never
    infer a target from the current working directory.
    """
    root = Path(project_root).resolve()
    if (root / "runtime" / "python311").is_dir():
        return root
    parent = root.parent
    if root.name.casefold() == "app" and (parent / "runtime" / "python311").is_dir():
        return parent
    return root


def pending_overlay_root() -> Path:
    """待补装目录：存放上次覆盖安装里没能替换、等下次启动补上的文件。"""
    return get_user_state_dir(PENDING_OVERLAY_DIR_NAME)


def _relative_overlay_path(value: object) -> str | None:
    """把登记的相对路径规整成 posix 写法；不安全或为空时返回 None。"""
    raw = str(value or "").replace("\\", "/").strip()
    if not raw:
        return None
    try:
        _resource_member_path(raw)
    except ValueError:
        return None
    return raw


def _load_pending_overlay(manifest_path: Path) -> dict:
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    if payload.get("version") != PENDING_OVERLAY_VERSION:
        return {}
    files = payload.get("files")
    entries: dict[str, dict] = {}
    if isinstance(files, list):
        for item in files:
            if not isinstance(item, dict):
                continue
            relative = _relative_overlay_path(item.get("path"))
            if relative is not None:
                entries[relative] = item
    return {
        "version": PENDING_OVERLAY_VERSION,
        "install_root": str(payload.get("install_root") or ""),
        "release": payload.get("release") if isinstance(payload.get("release"), dict) else {},
        "files": entries,
    }


def _pending_overlay_signature(entry: dict) -> tuple[int, int] | None:
    """补装登记时记下的「大小 + mtime」；清单被改坏时返回 None。"""
    size = entry.get("size")
    mtime_ns = entry.get("mtime_ns")
    if size is None or mtime_ns is None:
        return None
    try:
        return int(size), int(mtime_ns)
    except (TypeError, ValueError):
        return None


def _write_pending_overlay(manifest: dict) -> None:
    root = pending_overlay_root()
    manifest_path = root / PENDING_OVERLAY_MANIFEST_NAME
    entries = manifest.get("files") or {}
    if not entries:
        shutil.rmtree(root, ignore_errors=True)
        return
    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": PENDING_OVERLAY_VERSION,
        "install_root": str(manifest.get("install_root") or ""),
        "release": manifest.get("release") or {},
        "files": [entries[name] for name in sorted(entries)],
    }
    temporary = manifest_path.with_name(manifest_path.name + ".part")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(temporary, manifest_path)


def defer_overlay_leftovers(
    outcome: OverlayOutcome,
    target_root: Path,
    *,
    release: dict | None = None,
) -> tuple[str, ...]:
    """把没能替换的文件搬进待补装目录，登记给下次启动补上。

    登记时记下目标文件当时的「大小 + mtime」：如果之后有别的流程（比如完整离线安装器）
    换过这个文件，补装就会跳过它，不会用旧字节覆盖更新的版本。
    """
    staging = Path(outcome.staging) if outcome.staging is not None else None
    deferred: list[str] = []
    try:
        if staging is None or not staging.is_dir():
            return ()
        root = pending_overlay_root()
        files_root = root / PENDING_OVERLAY_FILES_NAME
        manifest_path = root / PENDING_OVERLAY_MANIFEST_NAME
        manifest = _load_pending_overlay(manifest_path)
        if manifest:
            recorded_root = Path(manifest.get("install_root") or ".")
            if canonical_path(recorded_root) != canonical_path(target_root):
                # 上一次的待补装项属于另一个安装目录：连同暂存文件一起丢弃，
                # 不让它们永远占着用户根。
                shutil.rmtree(root, ignore_errors=True)
                manifest = {}
        manifest.setdefault("version", PENDING_OVERLAY_VERSION)
        manifest["install_root"] = str(target_root)
        if release:
            manifest["release"] = dict(release)
        entries = manifest.setdefault("files", {})
        for relative in outcome.locked:
            normalized = _relative_overlay_path(relative)
            if normalized is None:
                continue
            source = staging / Path(normalized)
            if not source.is_file():
                continue
            destination = files_root / Path(normalized)
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, destination)
            except OSError:
                try:
                    shutil.copy2(source, destination)
                except OSError:
                    continue
            try:
                stat = (Path(target_root) / Path(normalized)).stat()
                size: int | None = int(stat.st_size)
                mtime_ns: int | None = int(stat.st_mtime_ns)
            except OSError:
                size, mtime_ns = None, None
            entries[normalized] = {
                "path": normalized,
                "size": size,
                "mtime_ns": mtime_ns,
            }
            deferred.append(normalized)
        if not deferred:
            return ()
        _write_pending_overlay(manifest)
        return tuple(sorted(deferred))
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def apply_pending_overlay(install_root: Path | None = None) -> tuple[str, ...]:
    """启动时补装上次更新里被占用、没能替换的文件；失败静默留给下次启动。

    必须在桌宠加载这些模块之前运行（见 ``lib/core/qt_desktop_pet.py`` 的启动钩子），
    这样被换掉的模块与它依赖的 DLL 才会同时是最新的一份。
    """
    root = _installation_root(install_root or _PROJECT_ROOT)
    manifest_path = pending_overlay_root() / PENDING_OVERLAY_MANIFEST_NAME
    applied = _apply_pending_files(root, manifest_path) if manifest_path.is_file() else ()
    # 执行覆盖的是旧客户端。即使没有待补装文件，新版本首次运行时也要检查遗留扩展。
    if not manifest_path.is_file():
        _cleanup_legacy_tokenizers(root)
    return applied


def _apply_pending_files(root: Path, manifest_path: Path) -> tuple[str, ...]:
    manifest = _load_pending_overlay(manifest_path)
    entries = manifest.get("files") or {}
    if not entries:
        _write_pending_overlay({"files": {}})
        return ()
    if manifest.get("install_root") and canonical_path(
        manifest["install_root"]
    ) != canonical_path(root):
        _write_pending_overlay({"files": {}})
        return ()
    files_root = pending_overlay_root() / PENDING_OVERLAY_FILES_NAME
    applied: list[str] = []
    remaining: dict[str, dict] = {}
    for relative, entry in entries.items():
        source = files_root / Path(relative)
        target = root / Path(relative)
        if not source.is_file():
            continue
        try:
            stat = target.stat()
            current = (int(stat.st_size), int(stat.st_mtime_ns))
        except OSError:
            current = None
        recorded = _pending_overlay_signature(entry)
        if recorded is not None and current != recorded:
            # 安装目录里这个文件已经被别的流程换过，补装不再适用。
            source.unlink(missing_ok=True)
            continue
        if current is not None and _same_content(source, target, strict=True):
            source.unlink(missing_ok=True)
            applied.append(relative)
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        except OSError:
            remaining[relative] = entry
            continue
        source.unlink(missing_ok=True)
        applied.append(relative)
    _write_pending_overlay(
        {
            "install_root": str(root),
            "release": manifest.get("release") or {},
            "files": remaining,
        }
    )
    return tuple(sorted(applied))


def _write_pending_release(path: Path, release: dict) -> None:
    path.write_text(
        json.dumps(
            {
                "version": str(release.get("tag") or "latest"),
                "installed_at": str(release.get("published_at") or ""),
                "revision": str(release.get("revision") or ""),
                "source": str(release.get("source") or ""),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def launch_update_installer(
    installer_path: Path,
    project_root: Path,
    state_path: Path,
    release: dict,
    *,
    restart_command: Sequence[str] | None = None,
) -> subprocess.Popen:
    """Launch the downloaded native offline installer in a detached process.

    ``restart_command`` is accepted for API compatibility with older callers;
    the native installer owns the post-install launch and does not execute a
    caller-provided Python or batch command.
    """
    del restart_command
    installer = Path(installer_path).resolve()
    validate_update_installer(installer)
    target_root = _installation_root(Path(project_root))
    state_destination = Path(state_path).resolve()
    pending_state = installer.parent / f".fsv-release-{os.getpid()}-{int(time.time() * 1000)}.json"
    _write_pending_release(pending_state, release)
    command = [
        str(installer),
        "--update-target",
        str(target_root),
        "--update-state",
        str(state_destination),
        "--update-state-source",
        str(pending_state),
    ]
    try:
        return subprocess.Popen(command, **_detached_kwargs())
    except OSError:
        return subprocess.Popen(
            command,
            **_detached_kwargs(include_breakaway=False),
        )


# 独立更新器随 payload 发布在 <install>/app 下，但更新时必须先从安装目录复制出去：
# 它要切换（重命名）整个安装目录，自己若仍在安装目录里运行，目录就会被自己锁住。
UPDATER_WORKSPACE_NAME = "updates"


def _updater_workspace_root() -> Path:
    return Path(tempfile.gettempdir()) / "FlyingSnowVelvet" / UPDATER_WORKSPACE_NAME


def cleanup_update_workspaces(*, keep: Path | None = None) -> None:
    """删除已结束的更新器工作目录。

    交接目录里有一份完整的资源 ZIP；更新器退出后它就不再需要。启动时清理一次，
    避免用户每更新一次都在 ``%TEMP%`` 多留几百兆。``keep`` 用于测试或调用方想保留
    当前工作区时跳过该目录。
    """
    root = _updater_workspace_root()
    if not root.is_dir():
        return
    kept = Path(keep).resolve() if keep is not None else None
    for child in root.iterdir():
        if not child.is_dir():
            continue
        try:
            if kept is not None and child.resolve() == kept:
                continue
            updater = child / UPDATER_EXE_NAME
            if updater.is_file():
                try:
                    with updater.open("ab"):
                        pass
                except OSError:
                    # A live updater holds its own EXE.  Never delete a workspace
                    # whose process is still replacing the install directory.
                    continue
            shutil.rmtree(child, ignore_errors=True)
        except OSError:
            continue


def updater_executable(install_root: Path | None = None) -> Path:
    """返回当前安装的独立更新器路径（未安装时为不存在路径）。"""
    root = _installation_root(install_root or _PROJECT_ROOT)
    return root / "app" / UPDATER_EXE_NAME


def can_hand_off_to_updater(install_root: Path | None = None) -> bool:
    """能否把更新交给独立更新器：需要安装标记与更新器本体都在。

    源码工作区既没有 ``.fsv-install-root`` 也没有 `FSVUpdater.exe`，调用方此时应回退到
    旧的就地覆盖流程，而不是让用户以为更新已经开始。
    """
    # UpdateManager 传来的是 <安装根>/app，标记与 runtime 都在它的上一级。
    root = _installation_root(install_root or _PROJECT_ROOT)
    return _has_install_marker(root) and (root / "app" / UPDATER_EXE_NAME).is_file()


def prepare_update_handoff(
    bundle_path: Path,
    project_root: Path,
    state_path: Path,
    release: dict,
    *,
    archive_sha256: str,
    install_root: Path | None = None,
) -> tuple[Path, list[str]]:
    """把资源包、更新器和待写状态复制进更新器私有工作目录。

    返回 ``(工作目录, 启动参数)``。工作目录位于 ``%TEMP%\\FlyingSnowVelvet\\updates``，
    与安装目录不同卷也没关系：更新器先从那里解压到安装卷的暂存目录，再原子切换。
    ``archive_sha256`` 必须是发布清单里的哈希，更新器会用它再校验一次落盘副本。
    """
    digest = str(archive_sha256 or "").strip().casefold()
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise ValueError("更新清单缺少有效的 SHA-256，无法交给独立更新器")
    bundle = Path(bundle_path).resolve()
    if not bundle.is_file():
        raise ValueError("资源包不存在，请重新下载。")
    root = _installation_root(install_root or project_root)
    if not _has_install_marker(root):
        raise ValueError("当前目录不是安装版，无法使用独立更新器。")
    source_updater = root / "app" / UPDATER_EXE_NAME
    if not source_updater.is_file():
        raise ValueError("安装目录缺少独立更新器，请重新安装发行版。")
    restart_launcher = root / "app" / "启动飞行雪绒.exe"
    if not restart_launcher.is_file():
        raise ValueError("安装目录缺少启动器，无法自动重启。")
    state_destination = Path(state_path).resolve()
    try:
        state_destination.relative_to(root)
    except ValueError as exc:
        raise ValueError("更新状态文件必须位于安装目录内") from exc

    # 下载和交接共享同一个 updates 目录，复制完成前必须保留本次下载。
    cleanup_update_workspaces(keep=bundle.parent)
    workspace = _updater_workspace_root() / uuid.uuid4().hex
    workspace.mkdir(parents=True, exist_ok=False)
    resource_copy = workspace / "Resources.zip"
    updater_copy = workspace / UPDATER_EXE_NAME
    shutil.copyfile(bundle, resource_copy)
    shutil.copy2(source_updater, updater_copy)
    pending_state = workspace / "pending_release.json"
    _write_pending_release(pending_state, release)
    command = [
        str(updater_copy),
        "--update-mode",
        "update",
        "--update-target",
        str(root),
        "--update-parent",
        str(os.getpid()),
        "--update-resource",
        str(resource_copy),
        "--update-restart",
        str(restart_launcher),
        "--update-state",
        str(state_destination),
        "--update-state-source",
        str(pending_state),
        "--update-sha256",
        digest,
    ]
    return workspace, command


def _launch_elevated_updater(command: Sequence[str]) -> None:
    """用 UAC ``runas`` 启动更新器。

    更新器清单是 ``requireAdministrator``：安装目录默认位于 ``Program Files``，
    重命名整个安装根需要管理员令牌。``subprocess.Popen`` 直接运行带提权清单的
    EXE 会得到 WinError 740，因此这里必须走 ``ShellExecuteExW``。
    """
    if os.name != "nt":
        raise OSError("独立更新器仅支持 Windows")
    import ctypes
    from ctypes import wintypes

    arguments = [str(item) for item in command]
    if not arguments:
        raise ValueError("更新器启动参数为空")

    class ShellExecuteInfoW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", ctypes.c_ulong),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIcon", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    executable = Path(arguments[0]).resolve()
    parameters = subprocess.list2cmdline(arguments[1:])
    info = ShellExecuteInfoW()
    info.cbSize = ctypes.sizeof(ShellExecuteInfoW)
    info.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = str(executable)
    info.lpParameters = parameters
    info.lpDirectory = str(executable.parent)
    info.nShow = 1  # SW_SHOWNORMAL
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(ShellExecuteInfoW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    if not shell32.ShellExecuteExW(ctypes.pointer(info)):
        error = ctypes.get_last_error()
        if error == 1223:  # ERROR_CANCELLED：用户拒绝 UAC
            raise OSError(error, "用户取消了管理员授权，更新未开始")
        raise OSError(error, f"无法启动独立更新器（错误代码 {error}）")
    if info.hProcess:
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(info.hProcess)


def launch_update_handoff(command: Sequence[str]) -> None:
    """以提权方式启动独立更新器，成功后桌宠应立即退出。"""
    arguments = [str(item) for item in command]
    if not arguments:
        raise ValueError("更新器启动参数为空")
    _launch_elevated_updater(arguments)
