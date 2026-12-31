#!/usr/bin/env python3
"""Mount hot-plugged USB filesystems for the Phoniebox jukebox.

The service runs as root. It mounts supported USB filesystems below a
root-owned source directory, exposes them as bind mounts below the MPD music
directory, publishes a JSON status file and accepts safe-eject requests on a
Unix socket. It never formats, repairs or force-unmounts a medium.
"""

import argparse
import ctypes
import errno
import grp
import json
import logging
import os
import pwd
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Iterable, List, Optional

SUPPORTED_FILESYSTEMS = frozenset({'vfat', 'exfat', 'ext4', 'ntfs'})
UUID_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')
LIBRARY_SUBDIR = 'usb'
SYSTEM_MOUNT_POINTS = frozenset({'/', '/boot', '/boot/firmware'})
ALLOWED_SOCKET_UIDS = frozenset({0})

# Linux mount API constants (include/uapi/linux/mount.h)
AT_FDCWD = -100
OPEN_TREE_CLONE = 1
MOVE_MOUNT_F_EMPTY_PATH = 0x00000004
MOVE_MOUNT_T_EMPTY_PATH = 0x00000040
SYS_OPEN_TREE = 428
SYS_MOVE_MOUNT = 429


class LibraryPathInvalid(RuntimeError):
    """Raised when the USB bind target cannot be used safely."""


@dataclass(frozen=True)
class ServiceConfig:
    source_root: str
    library_root: str
    owner: str
    group: str
    status_file: str
    socket_path: str

    @property
    def mounts_root(self) -> str:
        return os.path.join(self.source_root, 'mounts')

    @property
    def library_source(self) -> str:
        return os.path.join(self.source_root, 'library')

    @property
    def library_target(self) -> str:
        return os.path.join(self.library_root, LIBRARY_SUBDIR)


@dataclass(frozen=True)
class MountEntry:
    mount_point: str
    source: str
    major_minor: str
    options: str = ''


@dataclass(frozen=True)
class BlockDeviceInfo:
    sys_name: str
    device_node: str
    fs_uuid: str
    fs_label: str
    fs_type: str
    fs_usage: str
    disk_sys_name: str
    disk_transport: str
    disk_removable: bool
    major_minor: str


@dataclass(frozen=True)
class MountRecord:
    uuid: str
    label: str
    device: str
    fs_type: str
    source_mount_point: str
    mount_point: str
    read_only: bool
    size_bytes: int
    free_bytes: int

    def as_dict(self) -> dict:
        return {
            'uuid': self.uuid,
            'label': self.label,
            'device': self.device,
            'source_mount_point': self.source_mount_point,
            'mount_point': self.mount_point,
            'fs_type': self.fs_type,
            'read_only': self.read_only,
            'size_bytes': self.size_bytes,
            'free_bytes': self.free_bytes,
            'state': 'mounted',
        }


def load_config(path: str) -> ServiceConfig:
    """Read a flat KEY=value service configuration file."""
    values = {}
    with open(path, encoding='utf-8') as stream:
        for line in stream:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if '=' not in line:
                raise ValueError(f'Invalid configuration line: {line}')
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip()

    required = ('SOURCE_ROOT', 'LIBRARY_ROOT', 'OWNER', 'GROUP',
                'STATUS_FILE', 'SOCKET_PATH')
    missing = [key for key in required if not values.get(key)]
    if missing:
        raise ValueError(f'Missing configuration keys: {", ".join(missing)}')

    for key in ('SOURCE_ROOT', 'LIBRARY_ROOT', 'STATUS_FILE', 'SOCKET_PATH'):
        if not os.path.isabs(values[key]):
            raise ValueError(f'{key} must be an absolute path')

    return ServiceConfig(
        source_root=os.path.normpath(values['SOURCE_ROOT']),
        library_root=os.path.normpath(values['LIBRARY_ROOT']),
        owner=values['OWNER'],
        group=values['GROUP'],
        status_file=values['STATUS_FILE'],
        socket_path=values['SOCKET_PATH'],
    )


def _unescape_mountinfo(value: str) -> str:
    """Decode the octal escapes used by /proc/self/mountinfo."""
    return (value
            .replace('\\040', ' ')
            .replace('\\011', '\t')
            .replace('\\012', '\n')
            .replace('\\134', '\\'))


def parse_mountinfo(text: str) -> List[MountEntry]:
    """Parse /proc/self/mountinfo into mount entries."""
    entries = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 7 or '-' not in fields:
            continue
        separator = fields.index('-')
        if separator + 2 >= len(fields):
            continue
        entries.append(MountEntry(
            mount_point=_unescape_mountinfo(fields[4]),
            source=_unescape_mountinfo(fields[separator + 2]),
            major_minor=fields[2],
            options=fields[5],
        ))
    return entries


def read_mountinfo(path: str = '/proc/self/mountinfo') -> List[MountEntry]:
    try:
        with open(path, encoding='utf-8') as stream:
            return parse_mountinfo(stream.read())
    except OSError:
        return []


def _stat_major_minor(path: str, stat_fn=os.stat) -> Optional[str]:
    try:
        info = stat_fn(path)
    except OSError:
        return None
    if not stat.S_ISBLK(info.st_mode):
        return None
    return f'{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}'


def _disk_from_major_minor(major_minor: str, sys_dev_block: str) -> Optional[str]:
    path = os.path.join(sys_dev_block, major_minor)
    if not os.path.exists(path):
        return None
    real = os.path.realpath(path)
    if os.path.exists(os.path.join(real, 'partition')):
        real = os.path.dirname(real)
    return os.path.basename(real)


def system_disk_names(mountinfo_text: str, swaps_text: str,
                      sys_dev_block: str = '/sys/dev/block') -> set:
    """Return the kernel names of disks that carry root, boot or swap."""
    disks = set()
    for entry in parse_mountinfo(mountinfo_text):
        if entry.mount_point not in SYSTEM_MOUNT_POINTS:
            continue
        disk = _disk_from_major_minor(entry.major_minor, sys_dev_block)
        if disk:
            disks.add(disk)
    for line in swaps_text.splitlines()[1:]:
        fields = line.split()
        if not fields:
            continue
        major_minor = _stat_major_minor(fields[0])
        if not major_minor:
            continue
        disk = _disk_from_major_minor(major_minor, sys_dev_block)
        if disk:
            disks.add(disk)
    return disks


def _device_property(device, key: str, default: str = '') -> str:
    getter = getattr(device, 'get', None)
    if getter is None:
        return default
    try:
        value = getter(key, default)
    except TypeError:
        value = getter(key)
    return '' if value is None else str(value)


def _parent_disk(device):
    current = device
    while current is not None:
        if _device_property(current, 'DEVTYPE') == 'disk':
            return current
        current = getattr(current, 'parent', None)
    return device


def udev_block_device_info(device) -> BlockDeviceInfo:
    """Normalize a pyudev-like block device into a plain record."""
    disk = _parent_disk(device)
    device_node = getattr(device, 'device_node', None) or ''
    major_minor = _stat_major_minor(device_node) if device_node else None
    # Block devices normally expose the bus through ID_BUS; TRAN is not
    # present on every kernel's block-device record.
    transport = (
        _device_property(disk, 'TRAN')
        or _device_property(disk, 'ID_BUS')
        or _device_property(device, 'ID_BUS'))
    return BlockDeviceInfo(
        sys_name=str(getattr(device, 'sys_name', '') or ''),
        device_node=str(device_node),
        fs_uuid=_device_property(device, 'ID_FS_UUID'),
        fs_label=_device_property(device, 'ID_FS_LABEL'),
        fs_type=_device_property(device, 'ID_FS_TYPE'),
        fs_usage=_device_property(device, 'ID_FS_USAGE'),
        disk_sys_name=str(getattr(disk, 'sys_name', '') or ''),
        disk_transport=transport,
        disk_removable=(
            _device_property(disk, 'RM') == '1'
            or _device_property(device, 'RM') == '1'),
        major_minor=major_minor or '',
    )


def valid_uuid(uuid: str) -> bool:
    return bool(uuid and UUID_PATTERN.match(uuid) and uuid not in {'.', '..'})


def _same_device(info: BlockDeviceInfo, entry: MountEntry) -> bool:
    if info.major_minor and entry.major_minor:
        return info.major_minor == entry.major_minor
    if info.device_node and entry.source:
        return os.path.realpath(info.device_node) == os.path.realpath(entry.source)
    return False


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def mounted_outside(info: BlockDeviceInfo, mounts: Iterable[MountEntry],
                    config: ServiceConfig) -> bool:
    """Return whether the device is mounted outside our own allowed roots."""
    for entry in mounts:
        if not _same_device(info, entry):
            continue
        if _inside(entry.mount_point, config.source_root):
            continue
        if _inside(entry.mount_point, config.library_target):
            continue
        return True
    return False


def candidate_reason(info: BlockDeviceInfo, system_disks: set,
                     mounts: Iterable[MountEntry],
                     config: ServiceConfig) -> Optional[str]:
    """Return why a device is not a candidate, or None when it is one."""
    if info.fs_usage != 'filesystem':
        return 'not_filesystem'
    if info.fs_type not in SUPPORTED_FILESYSTEMS:
        return 'unsupported_filesystem'
    if not info.fs_uuid:
        return 'missing_uuid'
    if not valid_uuid(info.fs_uuid):
        return 'invalid_uuid'
    is_usb = info.disk_transport == 'usb' or info.disk_removable
    if not is_usb:
        return 'not_usb'
    if info.disk_sys_name in system_disks:
        return 'system_disk'
    mounts = list(mounts)
    if mounted_outside(info, mounts, config):
        return 'mounted_elsewhere'
    return None


def mount_options(fs_type: str, owner: str, group: str,
                  read_only: bool = False) -> str:
    """Build the mount options for one supported filesystem."""
    if fs_type not in SUPPORTED_FILESYSTEMS:
        raise ValueError(f'Unsupported filesystem: {fs_type}')
    options = ['ro' if read_only else 'rw', 'nosuid', 'nodev', 'noexec',
               'noatime']
    if fs_type in ('vfat', 'exfat', 'ntfs'):
        options.extend([f'uid={owner}', f'gid={group}', 'umask=0002'])
    if fs_type == 'vfat':
        options.extend(['iocharset=utf8', 'flush'])
    return ','.join(options)


def mount_type_argument(fs_type: str) -> str:
    return 'ntfs-3g' if fs_type == 'ntfs' else fs_type


def run_command(argv: List[str], timeout: int = 60):
    return subprocess.run(argv, capture_output=True, text=True,
                          timeout=timeout, check=False)


class FdMountApi:
    """Thin wrapper around open_tree(2) and move_mount(2)."""

    def __init__(self, libc=None):
        self._libc = libc or ctypes.CDLL(None, use_errno=True)
        self._open_tree = getattr(self._libc, 'open_tree', None)
        self._move_mount = getattr(self._libc, 'move_mount', None)
        if self._open_tree is not None:
            self._open_tree.argtypes = [ctypes.c_int, ctypes.c_char_p,
                                        ctypes.c_uint]
            self._open_tree.restype = ctypes.c_int
        if self._move_mount is not None:
            self._move_mount.argtypes = [ctypes.c_int, ctypes.c_char_p,
                                         ctypes.c_int, ctypes.c_char_p,
                                         ctypes.c_uint]
            self._move_mount.restype = ctypes.c_int

    def _check(self, result: int, path: str):
        if result >= 0:
            return result
        error = ctypes.get_errno() or errno.EIO
        raise OSError(error, os.strerror(error), path)

    def open_tree(self, path: str) -> int:
        flags = OPEN_TREE_CLONE | getattr(os, 'O_CLOEXEC', 0)
        path_bytes = os.fsencode(path)
        ctypes.set_errno(0)
        if self._open_tree is not None:
            result = self._open_tree(AT_FDCWD, path_bytes, flags)
        else:
            result = self._libc.syscall(
                ctypes.c_long(SYS_OPEN_TREE), ctypes.c_int(AT_FDCWD),
                ctypes.c_char_p(path_bytes), ctypes.c_uint(flags))
        return self._check(result, path)

    def move_mount(self, tree_fd: int, target_fd: int) -> None:
        flags = MOVE_MOUNT_F_EMPTY_PATH | MOVE_MOUNT_T_EMPTY_PATH
        ctypes.set_errno(0)
        if self._move_mount is not None:
            result = self._move_mount(tree_fd, b'', target_fd, b'', flags)
        else:
            result = self._libc.syscall(
                ctypes.c_long(SYS_MOVE_MOUNT), ctypes.c_int(tree_fd),
                ctypes.c_char_p(b''), ctypes.c_int(target_fd),
                ctypes.c_char_p(b''), ctypes.c_uint(flags))
        self._check(result, f'fd {target_fd}')

    def bind(self, source: str, target: str) -> int:
        tree_fd = self.open_tree(source)
        target_fd = None
        try:
            target_fd = os.open(target, os.O_DIRECTORY | os.O_NOFOLLOW)
            self.move_mount(tree_fd, target_fd)
            return target_fd
        except Exception:
            if target_fd is not None:
                os.close(target_fd)
            raise
        finally:
            os.close(tree_fd)


class LinuxMountOperations:
    """Mount operations used by the running service."""

    def __init__(self, runner=run_command, fd_api=None,
                 disk_usage=shutil.disk_usage):
        self._runner = runner
        self._fd_api = fd_api or FdMountApi()
        self._disk_usage = disk_usage

    def mount_device(self, info: BlockDeviceInfo, options: str,
                     target: str):
        source = f'/dev/disk/by-uuid/{info.fs_uuid}'
        return self._runner([
            'mount', '-t', mount_type_argument(info.fs_type),
            '-o', options, source, target,
        ])

    def bind(self, source: str, target: str):
        return self._fd_api.bind(source, target)

    def unmount(self, path: str, lazy: bool = False):
        argv = ['umount']
        if lazy:
            argv.append('-l')
        argv.append(path)
        return self._runner(argv)

    def disk_usage(self, path: str):
        return self._disk_usage(path)


class SystemProbe:
    """Read system information from procfs and sysfs."""

    def __init__(self, mountinfo_path: str = '/proc/self/mountinfo',
                 swaps_path: str = '/proc/swaps',
                 sys_dev_block: str = '/sys/dev/block'):
        self._mountinfo_path = mountinfo_path
        self._swaps_path = swaps_path
        self._sys_dev_block = sys_dev_block

    def current_mounts(self):
        return read_mountinfo(self._mountinfo_path)

    def system_disks(self):
        try:
            with open(self._mountinfo_path, encoding='utf-8') as stream:
                mountinfo = stream.read()
        except OSError:
            mountinfo = ''
        try:
            with open(self._swaps_path, encoding='utf-8') as stream:
                swaps = stream.read()
        except OSError:
            swaps = ''
        return system_disk_names(mountinfo, swaps, self._sys_dev_block)


class UdevProvider:
    """pyudev access kept behind a small interface for tests."""

    def __init__(self):
        import pyudev
        self._pyudev = pyudev
        self._context = pyudev.Context()

    def list_devices(self):
        return list(self._context.list_devices(subsystem='block'))

    def new_monitor(self):
        monitor = self._pyudev.Monitor.from_netlink(self._context)
        monitor.filter_by(subsystem='block')
        return monitor


class UsbStorageService:
    """Mount manager with a status file, a socket and a udev monitor."""

    def __init__(self, config: ServiceConfig, *, provider, ops, probe,
                 logger: logging.Logger):
        self.config = config
        self.provider = provider
        self.ops = ops
        self.probe = probe
        self.logger = logger
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._mounts = {}
        self._errors = {}
        self._socket = None
        self._socket_thread = None
        self._library_bind_fd = None
        self._system_disks = set()
        self._owner_uid = pwd.getpwnam(config.owner).pw_uid
        self._group_gid = grp.getgrnam(config.group).gr_gid

    # -- lifecycle -----------------------------------------------------

    def startup(self):
        with self._lock:
            self._prepare_directories()
            self._cleanup_leftover_directories()
            self._system_disks = self.probe.system_disks()
            self._reconcile()
            self._write_status()

    def run(self):
        self.startup()
        self.start_socket_server()
        monitor = self.provider.new_monitor()
        try:
            while not self._stop.is_set():
                event = monitor.poll(timeout=0.5)
                if event is not None:
                    self._handle_event(event)
        finally:
            self.shutdown()

    def request_stop(self):
        self._stop.set()

    def shutdown(self):
        self._stop.set()
        self._close_socket_server()
        with self._lock:
            for uuid in list(self._mounts):
                self._release_after_removal(uuid, lazy=False)
            self._cleanup_library_bind()
            self._remove_status_file()

    # -- preparation ---------------------------------------------------

    def _prepare_directories(self):
        for path in (self.config.source_root, self.config.mounts_root,
                     self.config.library_source):
            os.makedirs(path, mode=0o755, exist_ok=True)
            os.chmod(path, 0o755)
            self._chown_root(path)
        try:
            library_info = os.lstat(self.config.library_root)
        except FileNotFoundError:
            raise LibraryPathInvalid('library_path_invalid') from None
        if (stat.S_ISLNK(library_info.st_mode)
                or not stat.S_ISDIR(library_info.st_mode)):
            raise LibraryPathInvalid('library_path_invalid')
        target = self.config.library_target
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            os.mkdir(target, 0o755)
            os.chmod(target, 0o755)
            self._chown_root(target)
        else:
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise LibraryPathInvalid('library_path_invalid')
            if os.listdir(target):
                if not self._is_mounted(target):
                    raise LibraryPathInvalid('library_path_invalid')
            else:
                os.chmod(target, 0o755)
                self._chown_root(target)
        self._ensure_library_bind()

    def _ensure_library_bind(self):
        target = self.config.library_target
        source = self.config.library_source
        for entry in self.probe.current_mounts():
            if os.path.normpath(entry.mount_point) != target:
                continue
            # A bind mount reports its original filesystem as the source, not
            # the directory it was cloned from. The root-owned target and the
            # fd-based mount keep the path itself safe.
            self._hold_library_bind_fd(target)
            return
        self._library_bind_fd = self.ops.bind(source, target)
        mounted = any(os.path.normpath(entry.mount_point) == target
                      for entry in self.probe.current_mounts())
        if not mounted:
            self._close_library_bind_fd()
            raise LibraryPathInvalid('library_path_invalid')

    def _hold_library_bind_fd(self, target):
        try:
            self._library_bind_fd = os.open(
                target, os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            self._library_bind_fd = None

    def _cleanup_library_bind(self):
        target = self.config.library_target
        if not self._is_mounted(target):
            self._close_library_bind_fd()
            return
        result = self.ops.unmount(target)
        if result.returncode != 0:
            self.logger.warning('Could not unmount %s: %s', target,
                                (result.stderr or '').strip())
        self._close_library_bind_fd()

    def _close_library_bind_fd(self):
        if self._library_bind_fd is not None:
            try:
                os.close(self._library_bind_fd)
            except OSError:
                pass
            self._library_bind_fd = None

    def _cleanup_leftover_directories(self):
        for root in (self.config.mounts_root, self.config.library_source):
            try:
                entries = list(os.scandir(root))
            except OSError:
                continue
            for entry in entries:
                if not valid_uuid(entry.name):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if self._is_mounted(entry.path):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if info.st_uid != 0 and os.geteuid() == 0:
                        continue
                    os.rmdir(entry.path)
                except OSError:
                    pass

    def _chown_root(self, path):
        if os.geteuid() == 0:
            os.chown(path, 0, 0)

    # -- device events -------------------------------------------------

    def _handle_event(self, event):
        action = getattr(event, 'action', None) or ''
        try:
            with self._lock:
                info = udev_block_device_info(event)
                if action == 'remove':
                    self._handle_remove(info)
                elif action in ('add', 'change'):
                    self._handle_add_or_change(info)
        except Exception:
            self.logger.exception('Failed to handle udev event %s', action)

    def _handle_remove(self, info: BlockDeviceInfo):
        uuid = info.fs_uuid
        if not valid_uuid(uuid):
            uuid = self._uuid_for_device(info.device_node)
        if not uuid or uuid not in self._mounts:
            return
        self._release_after_removal(uuid, lazy=True)
        self._write_status()

    def _handle_add_or_change(self, info: BlockDeviceInfo):
        reason = candidate_reason(info, self._system_disks,
                                  self.probe.current_mounts(), self.config)
        if reason in ('not_filesystem', 'unsupported_filesystem', 'not_usb',
                      'system_disk', 'mounted_elsewhere'):
            return
        if reason in ('missing_uuid', 'invalid_uuid'):
            self._error_for_device(info, reason)
            self._write_status()
            return

        uuid = info.fs_uuid
        existing = self._mounts.get(uuid)
        if existing is not None:
            if existing.device != info.device_node:
                self._errors[f'duplicate:{uuid}'] = (
                    f'Duplicate filesystem UUID {uuid}; ignoring '
                    f'{info.device_node}')
                self._write_status()
                return
            self._refresh_record(existing)
            self._errors.pop(f'mount:{uuid}', None)
            self._write_status()
            return

        record, error = self._mount_candidate(info)
        if error:
            self._errors[f'mount:{uuid}'] = error
            self._write_status()
            return
        self._mounts[uuid] = record
        self._errors.pop(f'mount:{uuid}', None)
        self._write_status()

    def _error_for_device(self, info: BlockDeviceInfo, reason: str):
        key = f'{reason}:{info.device_node or info.sys_name}'
        self._errors[key] = f'{reason}: {info.device_node or info.sys_name}'

    def _uuid_for_device(self, device_node: str) -> Optional[str]:
        for uuid, record in self._mounts.items():
            if record.device == device_node:
                return uuid
        return None

    def _refresh_record(self, record: MountRecord):
        try:
            usage = self.ops.disk_usage(record.source_mount_point)
        except OSError:
            return
        updated = MountRecord(
            uuid=record.uuid, label=record.label, device=record.device,
            fs_type=record.fs_type,
            source_mount_point=record.source_mount_point,
            mount_point=record.mount_point, read_only=record.read_only,
            size_bytes=usage.total, free_bytes=usage.free)
        self._mounts[record.uuid] = updated

    # -- mounting ------------------------------------------------------

    def _reconcile(self):
        mounts = self.probe.current_mounts()
        devices = [udev_block_device_info(device)
                   for device in self.provider.list_devices()]
        candidates = {}
        errors = {}
        for info in devices:
            reason = candidate_reason(info, self._system_disks, mounts,
                                      self.config)
            if reason in ('not_filesystem', 'unsupported_filesystem',
                          'not_usb', 'system_disk', 'mounted_elsewhere'):
                continue
            if reason in ('missing_uuid', 'invalid_uuid'):
                errors[f'{reason}:{info.device_node or info.sys_name}'] = (
                    f'{reason}: {info.device_node or info.sys_name}')
                continue
            if info.fs_uuid in candidates:
                if candidates[info.fs_uuid].device_node == info.device_node:
                    continue
                errors[f'duplicate:{info.fs_uuid}'] = (
                    f'Duplicate filesystem UUID {info.fs_uuid}; ignoring '
                    f'{info.device_node}')
                continue
            candidates[info.fs_uuid] = info

        self._cleanup_stale_mounts(set(candidates))
        records = {}
        for uuid, info in candidates.items():
            record, error = self._mount_candidate(info)
            if error:
                errors[f'mount:{uuid}'] = error
            else:
                records[uuid] = record
        self._mounts = records
        self._errors = errors

    def _cleanup_stale_mounts(self, candidate_uuids: set):
        stale_uuids = set()
        for entry in list(self.probe.current_mounts()):
            uuid = self._owned_uuid(entry)
            if not uuid or uuid in candidate_uuids:
                continue
            stale_uuids.add(uuid)
        for uuid in stale_uuids:
            device_present = os.path.lexists(f'/dev/disk/by-uuid/{uuid}')
            self._release_after_removal(uuid, lazy=not device_present)
        for uuid in list(self._mounts):
            if uuid not in candidate_uuids:
                self._mounts.pop(uuid, None)

    def _owned_uuid(self, entry: MountEntry) -> Optional[str]:
        for root in (self.config.library_target, self.config.mounts_root):
            if not _inside(entry.mount_point, root):
                continue
            if entry.mount_point == root:
                continue
            uuid = os.path.basename(entry.mount_point)
            if valid_uuid(uuid):
                return uuid
        return None

    def _mount_candidate(self, info: BlockDeviceInfo):
        source = os.path.join(self.config.mounts_root, info.fs_uuid)
        target = os.path.join(self.config.library_target, info.fs_uuid)
        source_existed = self._is_mounted(source)
        target_existed = self._is_mounted(target)
        mounted_source = source_existed
        mounted_target = target_existed
        read_only = self._is_read_only(source) if source_existed else False
        try:
            if not mounted_source:
                self._ensure_root_directory(source)
                read_only = self._mount_filesystem(info, source)
                mounted_source = True
            if not mounted_source:
                return None, f'Could not mount {info.device_node or info.fs_uuid}'
            if not mounted_target:
                self._ensure_root_directory(target)
                bind_fd = self.ops.bind(source, target)
                if isinstance(bind_fd, int):
                    os.close(bind_fd)
                mounted_target = True
            if not mounted_target:
                return None, f'Could not expose {info.device_node or info.fs_uuid}'
        except (OSError, subprocess.SubprocessError) as error:
            if not target_existed and self._is_mounted(target):
                self.ops.unmount(target)
            if not source_existed and self._is_mounted(source):
                self.ops.unmount(source)
            return None, f'Could not mount {info.device_node or info.fs_uuid}: {error}'
        try:
            usage = self.ops.disk_usage(source)
            size_bytes, free_bytes = usage.total, usage.free
        except OSError:
            size_bytes, free_bytes = 0, 0
        return MountRecord(
            uuid=info.fs_uuid, label=info.fs_label,
            device=info.device_node or f'/dev/disk/by-uuid/{info.fs_uuid}',
            fs_type=info.fs_type, source_mount_point=source,
            mount_point=target, read_only=read_only,
            size_bytes=size_bytes, free_bytes=free_bytes), None

    def _mount_filesystem(self, info: BlockDeviceInfo, source: str) -> bool:
        last_error = ''
        for read_only in (False, True):
            options = mount_options(info.fs_type, self.config.owner,
                                    self.config.group, read_only=read_only)
            result = self.ops.mount_device(info, options, source)
            if result.returncode == 0:
                return read_only
            last_error = (result.stderr or result.stdout or '').strip()
            self.logger.warning(
                'Mounting %s as %s failed: %s',
                info.device_node or info.fs_uuid,
                'read-only' if read_only else 'read-write', last_error)
        raise OSError(last_error or 'mount failed')

    def _ensure_root_directory(self, path: str):
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            os.mkdir(path, 0o755)
            os.chmod(path, 0o755)
            self._chown_root(path)
            return
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise OSError(f'Not a directory: {path}')
        if os.listdir(path):
            raise OSError(f'Directory is not empty: {path}')
        os.chmod(path, 0o755)
        self._chown_root(path)

    def _is_mounted(self, path: str) -> bool:
        normalized = os.path.normpath(path)
        return any(os.path.normpath(entry.mount_point) == normalized
                   for entry in self.probe.current_mounts())

    def _is_read_only(self, path: str) -> bool:
        normalized = os.path.normpath(path)
        for entry in self.probe.current_mounts():
            if os.path.normpath(entry.mount_point) != normalized:
                continue
            return 'ro' in entry.options.split(',')
        return False

    # -- unmounting ----------------------------------------------------

    def unmount(self, uuid: str) -> dict:
        with self._lock:
            if uuid not in self._mounts:
                return {'ok': False, 'error': 'unknown_uuid'}
            ok, error = self._release_after_removal(
                uuid, lazy=False)
            self._write_status()
            if ok:
                return {'ok': True}
            return {'ok': False, 'error': error}

    def _release_after_removal(self, uuid: str, *, lazy: bool):
        record = self._mounts.get(uuid)
        if record is None:
            target = os.path.join(self.config.library_target, uuid)
            source = os.path.join(self.config.mounts_root, uuid)
        else:
            target, source = record.mount_point, record.source_mount_point
        if lazy:
            self._lazy_unmount(target)
            self._lazy_unmount(source)
            ok, error = True, None
        else:
            ok, error = self._unmount_pair(target, source, uuid)
        if ok:
            self._mounts.pop(uuid, None)
            self._errors.pop(f'unmount:{uuid}', None)
            self._remove_empty_directory(target)
            self._remove_empty_directory(source)
        elif not lazy and record is not None:
            self._errors[f'unmount:{uuid}'] = (
                f'{error}: {record.device}')
        return ok, error

    def _unmount_pair(self, target: str, source: str, uuid: str):
        if self._is_mounted(target):
            result = self.ops.unmount(target)
            if result.returncode != 0:
                code = self._unmount_error(result)
                return False, code
        if self._is_mounted(source):
            result = self.ops.unmount(source)
            if result.returncode != 0:
                code = self._unmount_error(result)
                if self._is_mounted(source):
                    try:
                        if not self._is_mounted(target):
                            bind_fd = self.ops.bind(source, target)
                            if isinstance(bind_fd, int):
                                os.close(bind_fd)
                    except OSError:
                        self.logger.warning(
                            'Could not restore bind mount for %s', uuid)
                return False, code
        return True, None

    def _unmount_error(self, result) -> str:
        text = ((result.stderr or '') + ' ' + (result.stdout or '')).lower()
        if 'busy' in text or 'in use' in text:
            return 'busy'
        return 'unmount_failed'

    def _lazy_unmount(self, path: str):
        if not self._is_mounted(path):
            return
        result = self.ops.unmount(path, lazy=True)
        if result.returncode != 0:
            self.logger.warning(
                'Lazy unmount of %s failed: %s', path,
                (result.stderr or '').strip())

    def _remove_empty_directory(self, path: str):
        try:
            info = os.lstat(path)
        except OSError:
            return
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return
        if info.st_uid != 0 and os.geteuid() == 0:
            return
        try:
            os.rmdir(path)
        except OSError:
            pass

    # -- status and socket ---------------------------------------------

    def _write_status(self):
        payload = {
            'version': 1,
            'updated_at': time.time(),
            'mounts': [self._mounts[uuid].as_dict()
                       for uuid in sorted(self._mounts)],
            'errors': sorted(self._errors.values()),
        }
        status_file = self.config.status_file
        parent = os.path.dirname(status_file)
        if parent:
            os.makedirs(parent, mode=0o755, exist_ok=True)
        temporary = status_file + '.tmp'
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            descriptor = os.open(temporary, flags, 0o640)
            try:
                os.write(descriptor, json.dumps(
                    payload, ensure_ascii=False).encode('utf-8'))
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.chmod(temporary, 0o640)
            if os.geteuid() == 0:
                os.chown(temporary, 0, self._group_gid)
            os.replace(temporary, status_file)
        except OSError:
            self.logger.exception('Could not write status file %s', status_file)
            try:
                os.unlink(temporary)
            except OSError:
                pass

    def _remove_status_file(self):
        try:
            os.unlink(self.config.status_file)
        except OSError:
            pass

    def start_socket_server(self):
        path = self.config.socket_path
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, mode=0o755, exist_ok=True)
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(path)
        os.chmod(path, 0o660)
        if os.geteuid() == 0:
            os.chown(path, 0, self._group_gid)
        sock.listen(4)
        sock.settimeout(0.5)
        self._socket = sock
        self._socket_thread = threading.Thread(
            target=self._socket_loop, name='usb-storage-socket',
            daemon=True)
        self._socket_thread.start()

    def _socket_loop(self):
        while not self._stop.is_set():
            try:
                connection, _ = self._socket.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    return
                self.logger.exception('USB storage socket accept failed')
                continue
            try:
                self._serve_socket_connection(connection)
            except Exception:
                self.logger.exception('USB storage socket request failed')
            finally:
                connection.close()

    def _serve_socket_connection(self, connection):
        if not self._peer_allowed(connection):
            self._send_response(connection, {'ok': False,
                                             'error': 'forbidden'})
            return
        connection.settimeout(2.0)
        data = b''
        while b'\n' not in data and len(data) < 4096:
            chunk = connection.recv(4096)
            if not chunk:
                break
            data += chunk
        try:
            request = json.loads(data.split(b'\n', 1)[0].decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_response(connection, {'ok': False,
                                             'error': 'invalid_request'})
            return
        if not isinstance(request, dict) or request.get('command') != 'unmount':
            self._send_response(connection, {'ok': False,
                                             'error': 'unsupported_command'})
            return
        uuid = request.get('uuid')
        if not isinstance(uuid, str) or not valid_uuid(uuid):
            self._send_response(connection, {'ok': False,
                                             'error': 'invalid_uuid'})
            return
        self._send_response(connection, self.unmount(uuid))

    def _peer_allowed(self, connection) -> bool:
        try:
            credentials = connection.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED,
                struct.calcsize('3i'))
            _, uid, _ = struct.unpack('3i', credentials)
        except OSError:
            return False
        return uid == self._owner_uid or uid in ALLOWED_SOCKET_UIDS

    def _send_response(self, connection, response: dict):
        try:
            connection.sendall(json.dumps(response).encode('utf-8') + b'\n')
        except OSError:
            pass

    def _close_socket_server(self):
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None
        if self._socket_thread is not None:
            self._socket_thread.join(timeout=2.0)
            self._socket_thread = None
        try:
            os.unlink(self.config.socket_path)
        except OSError:
            pass


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Phoniebox USB storage service')
    parser.add_argument('--config', required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format='%(levelname)s %(message)s')
    logger = logging.getLogger('phoniebox-usb-storage')
    try:
        config = load_config(args.config)
        service = UsbStorageService(
            config, provider=UdevProvider(), ops=LinuxMountOperations(),
            probe=SystemProbe(), logger=logger)
    except (OSError, ValueError) as error:
        logger.error('Configuration error: %s', error)
        return 2

    def request_stop(signum, frame):
        logger.info('Received signal %s, stopping', signum)
        service.request_stop()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        service.run()
    except LibraryPathInvalid:
        logger.error('USB library path is invalid; refusing to start')
        return 3
    except Exception:
        logger.exception('USB storage service failed')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
