import grp
import importlib.util
import json
import logging
import os
import pwd
import socket
import stat
import subprocess
import sys
from configparser import ConfigParser
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT = (
    Path(__file__).parents[2]
    / 'resources'
    / 'system'
    / 'phoniebox_usb_storage.py'
)
SPEC = importlib.util.spec_from_file_location('phoniebox_usb_storage', SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FakeDevice:
    def __init__(self, *, device_node='', sys_name='', props=None,
                 parent=None, action=None):
        self.device_node = device_node
        self.sys_name = sys_name
        self._props = props or {}
        self.parent = parent
        self.action = action

    def get(self, key, default=None):
        return self._props.get(key, default)


class FakeProvider:
    def __init__(self, devices):
        self.devices = list(devices)

    def list_devices(self):
        return list(self.devices)

    def new_monitor(self):
        raise NotImplementedError


class FakeProbe:
    def __init__(self, mounts=None, disks=None):
        self.mounts = list(mounts or [])
        self.disks = set(disks or [])

    def current_mounts(self):
        return list(self.mounts)

    def system_disks(self):
        return set(self.disks)


class DiskUsage:
    def __init__(self, total, used, free):
        self.total = total
        self.used = used
        self.free = free


class FakeOps:
    def __init__(self, probe, *, busy=None, rw_fail=False):
        self.probe = probe
        self.busy = set(busy or ())
        self.rw_fail = rw_fail
        self.mount_calls = []
        self.bind_calls = []
        self.unmount_calls = []

    def mount_device(self, info, options, target):
        self.mount_calls.append((info.fs_uuid, options, target))
        if options.startswith('rw') and self.rw_fail:
            return subprocess.CompletedProcess(
                ['mount'], 1, '', 'the filesystem is not writable')
        self.probe.mounts.append(MODULE.MountEntry(
            mount_point=target,
            source=f'/dev/disk/by-uuid/{info.fs_uuid}',
            major_minor=info.major_minor or '8:1',
            options=options,
        ))
        return subprocess.CompletedProcess(['mount'], 0, '', '')

    def bind(self, source, target):
        self.bind_calls.append((source, target))
        self.probe.mounts.append(MODULE.MountEntry(
            mount_point=target, source=source, major_minor='0:0',
            options='rw,relatime',
        ))

    def unmount(self, path, lazy=False):
        self.unmount_calls.append((path, lazy))
        if path in self.busy:
            return subprocess.CompletedProcess(
                ['umount'], 32, '', 'target is busy')
        for index, entry in enumerate(self.probe.mounts):
            if entry.mount_point == path:
                del self.probe.mounts[index]
                return subprocess.CompletedProcess(['umount'], 0, '', '')
        return subprocess.CompletedProcess(
            ['umount'], 1, '', 'not mounted')

    def disk_usage(self, path):
        return DiskUsage(32000000000, 1000000000, 31000000000)


def current_user_group():
    owner = pwd.getpwuid(os.getuid()).pw_name
    group = grp.getgrgid(os.getgid()).gr_name
    return owner, group


def make_config(tmp_path):
    owner, group = current_user_group()
    return MODULE.ServiceConfig(
        source_root=str(tmp_path / 'run-usb'),
        library_root=str(tmp_path / 'audio'),
        owner=owner,
        group=group,
        status_file=str(tmp_path / 'status.json'),
        socket_path=str(tmp_path / 'usb.sock'),
    )


def device_info(uuid='ABCD-1234', fs_type='vfat', transport='usb',
                removable='1', fs_usage='filesystem', label='MUSIC',
                device_node='/dev/sdb1', disk_name='sdb', major_minor='8:1'):
    return MODULE.BlockDeviceInfo(
        sys_name='sdb1',
        device_node=device_node,
        fs_uuid=uuid,
        fs_label=label,
        fs_type=fs_type,
        fs_usage=fs_usage,
        disk_sys_name=disk_name,
        disk_transport=transport,
        disk_removable=removable == '1',
        major_minor=major_minor,
    )


def make_usb_device(uuid='ABCD-1234', fs_type='vfat', action=None):
    disk = FakeDevice(
        sys_name='sdb',
        props={'DEVTYPE': 'disk', 'TRAN': 'usb', 'RM': '1'})
    return FakeDevice(
        device_node='/dev/sdb1',
        sys_name='sdb1',
        props={
            'DEVTYPE': 'partition',
            'ID_FS_USAGE': 'filesystem',
            'ID_FS_TYPE': fs_type,
            'ID_FS_UUID': uuid,
            'ID_FS_LABEL': 'MUSIC',
        },
        parent=disk,
        action=action,
    )


def make_service(tmp_path, devices=None, mounts=None, disks=None, ops=None):
    config = make_config(tmp_path)
    os.makedirs(config.library_root, exist_ok=True)
    probe = FakeProbe(mounts=mounts, disks=disks)
    ops = ops or FakeOps(probe)
    service = MODULE.UsbStorageService(
        config,
        provider=FakeProvider(devices or []),
        ops=ops,
        probe=probe,
        logger=logging.getLogger('test-usb-storage'),
    )
    return service, probe, ops


def status_payload(tmp_path):
    return json.loads((tmp_path / 'status.json').read_text())


def test_load_config_parses_and_validates(tmp_path):
    path = tmp_path / 'usb.conf'
    path.write_text(
        '# comment\n'
        'SOURCE_ROOT=/run/phoniebox-usb\n'
        'LIBRARY_ROOT=/home/pi/audio\n'
        'OWNER=pi\n'
        'GROUP=pi\n'
        'STATUS_FILE=/run/status.json\n'
        'SOCKET_PATH=/run/usb.sock\n'
    )

    config = MODULE.load_config(str(path))

    assert config.source_root == '/run/phoniebox-usb'
    assert config.mounts_root == '/run/phoniebox-usb/mounts'
    assert config.library_source == '/run/phoniebox-usb/library'
    assert config.library_target == '/home/pi/audio/usb'

    path.write_text('SOURCE_ROOT=/run/phoniebox-usb\n')
    with pytest.raises(ValueError, match='Missing configuration keys'):
        MODULE.load_config(str(path))

    path.write_text(
        'SOURCE_ROOT=relative\n'
        'LIBRARY_ROOT=/audio\n'
        'OWNER=pi\n'
        'GROUP=pi\n'
        'STATUS_FILE=/run/status.json\n'
        'SOCKET_PATH=/run/usb.sock\n'
    )
    with pytest.raises(ValueError, match='absolute path'):
        MODULE.load_config(str(path))


def test_parse_mountinfo_decodes_escapes_and_options():
    line = (
        '36 35 98:0 /mnt\\040one /media/My\\040Drive rw,noatime master:1 '
        '- ext4 /dev/sda1 rw,errors=continue\n'
    )

    entries = MODULE.parse_mountinfo(line)

    assert len(entries) == 1
    assert entries[0].mount_point == '/media/My Drive'
    assert entries[0].source == '/dev/sda1'
    assert entries[0].major_minor == '98:0'
    assert entries[0].options == 'rw,noatime'


@pytest.mark.parametrize('fs_type', ['vfat', 'exfat', 'ext4', 'ntfs'])
def test_mount_options_keep_security_flags(fs_type):
    options = MODULE.mount_options(fs_type, 'pi', 'pi')

    parts = options.split(',')
    assert parts[0] == 'rw'
    assert {'nosuid', 'nodev', 'noexec', 'noatime'} <= set(parts)


def test_mount_options_match_filesystem_contract():
    vfat = MODULE.mount_options('vfat', 'pi', 'pi')
    exfat = MODULE.mount_options('exfat', 'pi', 'pi')
    ext4 = MODULE.mount_options('ext4', 'pi', 'pi')
    ntfs = MODULE.mount_options('ntfs', 'pi', 'pi')

    assert 'uid=pi' in vfat and 'gid=pi' in vfat
    assert 'umask=0002' in vfat and 'iocharset=utf8' in vfat
    assert 'flush' in vfat
    assert 'uid=pi' in exfat and 'umask=0002' in exfat
    assert 'iocharset=utf8' not in exfat
    assert 'uid=' not in ext4 and 'umask=' not in ext4
    assert 'uid=pi' in ntfs
    assert MODULE.mount_options('vfat', 'pi', 'pi', read_only=True).startswith('ro,')
    assert MODULE.mount_type_argument('ntfs') == 'ntfs-3g'
    assert MODULE.mount_type_argument('vfat') == 'vfat'


def test_mount_options_reject_unsupported_filesystem():
    with pytest.raises(ValueError):
        MODULE.mount_options('iso9660', 'pi', 'pi')


@pytest.mark.parametrize('info,disks,reason', [
    (device_info(fs_usage='raid'), set(), 'not_filesystem'),
    (device_info(fs_type='iso9660'), set(), 'unsupported_filesystem'),
    (device_info(uuid=''), set(), 'missing_uuid'),
    (device_info(uuid='../etc'), set(), 'invalid_uuid'),
    (device_info(transport='mmc', removable='0'), set(), 'not_usb'),
    (device_info(disk_name='mmcblk0'), {'mmcblk0'}, 'system_disk'),
])
def test_candidate_reason_filters(tmp_path, info, disks, reason):
    config = make_config(tmp_path)

    assert MODULE.candidate_reason(info, disks, [], config) == reason


def test_candidate_reason_accepts_usb_filesystem(tmp_path):
    config = make_config(tmp_path)

    assert MODULE.candidate_reason(
        device_info(), set(), [], config) is None
    assert MODULE.candidate_reason(
        device_info(transport='', removable='1'), set(), [], config) is None


def test_udev_info_uses_id_bus_when_transport_is_missing(tmp_path):
    disk = FakeDevice(
        sys_name='sda',
        props={'DEVTYPE': 'disk', 'ID_BUS': 'usb'})
    partition = FakeDevice(
        device_node='/dev/sda1',
        sys_name='sda1',
        props={
            'DEVTYPE': 'partition',
            'ID_BUS': 'usb',
            'ID_FS_USAGE': 'filesystem',
            'ID_FS_TYPE': 'ext4',
            'ID_FS_UUID': '35333968-3a44-474b-af39-4e0cabf3bcd4',
        },
        parent=disk,
    )

    info = MODULE.udev_block_device_info(partition)

    assert info.disk_transport == 'usb'
    assert info.disk_removable is False
    assert MODULE.candidate_reason(
        info, set(), [], make_config(tmp_path)) is None


def test_candidate_reason_excludes_foreign_and_allows_own_mounts(tmp_path):
    config = make_config(tmp_path)
    info = device_info(major_minor='8:1')
    foreign = MODULE.MountEntry('/media/user/MUSIC', '/dev/sdb1', '8:1')
    own_source = MODULE.MountEntry(config.mounts_root + '/ABCD-1234',
                                   '/dev/sdb1', '8:1')
    own_target = MODULE.MountEntry(config.library_target + '/ABCD-1234',
                                   '/dev/sdb1', '8:1')

    assert MODULE.candidate_reason(info, set(), [foreign], config) == 'mounted_elsewhere'
    assert MODULE.candidate_reason(info, set(), [own_source], config) is None
    assert MODULE.candidate_reason(info, set(), [own_target], config) is None


def test_system_disk_names_resolves_root_and_swap(tmp_path, monkeypatch):
    sys_block = tmp_path / 'sys' / 'block'
    sys_block.mkdir(parents=True)
    disk_dir = tmp_path / 'sys' / 'devices' / 'sda'
    part_dir = disk_dir / 'sda2'
    part_dir.mkdir(parents=True)
    (part_dir / 'partition').write_text('2\n')
    (sys_block / '8:2').symlink_to(part_dir)
    (sys_block / '8:0').symlink_to(disk_dir)
    swap_disk = tmp_path / 'sys' / 'devices' / 'sdb'
    swap_part = swap_disk / 'sdb1'
    swap_part.mkdir(parents=True)
    (swap_part / 'partition').write_text('1\n')
    (sys_block / '8:17').symlink_to(swap_part)

    monkeypatch.setattr(MODULE, '_stat_major_minor',
                        lambda path: '8:17' if path == '/dev/sdb1' else None)
    mountinfo = '1 0 8:2 / / rw,relatime - ext4 /dev/sda2 rw\n'
    swaps = 'Filename Type Size Used Priority\n/dev/sdb1 partition 1 0 -2\n'

    assert MODULE.system_disk_names(mountinfo, swaps, str(sys_block)) == {'sda', 'sdb'}


def test_startup_mounts_usb_and_writes_status(tmp_path):
    device = make_usb_device()
    service, probe, _ = make_service(tmp_path, devices=[device])

    service.startup()

    mount_points = {entry.mount_point for entry in probe.mounts}
    assert str(tmp_path / 'audio' / 'usb') in mount_points
    assert str(tmp_path / 'run-usb' / 'mounts' / 'ABCD-1234') in mount_points
    assert str(tmp_path / 'audio' / 'usb' / 'ABCD-1234') in mount_points
    payload = status_payload(tmp_path)
    assert payload['version'] == 1
    assert payload['errors'] == []
    assert payload['mounts'][0]['uuid'] == 'ABCD-1234'
    assert payload['mounts'][0]['label'] == 'MUSIC'
    assert payload['mounts'][0]['fs_type'] == 'vfat'
    assert payload['mounts'][0]['read_only'] is False
    assert payload['mounts'][0]['state'] == 'mounted'
    assert payload['mounts'][0]['mount_point'].endswith('audio/usb/ABCD-1234')
    assert stat.S_IMODE(
        (tmp_path / 'status.json').stat().st_mode) == 0o640
    assert str(tmp_path / 'audio' / 'usb').endswith('usb')


def test_ro_fallback_is_reported(tmp_path):
    service, _, ops = make_service(tmp_path, devices=[make_usb_device()])
    ops.rw_fail = True

    service.startup()

    payload = status_payload(tmp_path)
    assert payload['mounts'][0]['read_only'] is True
    assert ops.mount_calls[0][1].startswith('rw,')
    assert ops.mount_calls[1][1].startswith('ro,')


def test_add_and_remove_events_update_mounts_and_status(tmp_path):
    service, probe, _ = make_service(tmp_path)
    device = make_usb_device(action='add')
    service.startup()

    service._handle_event(device)

    assert status_payload(tmp_path)['mounts'][0]['uuid'] == 'ABCD-1234'
    assert len(service._mounts) == 1

    device.action = 'remove'
    service._handle_event(device)

    assert service._mounts == {}
    assert status_payload(tmp_path)['mounts'] == []
    assert not any('ABCD-1234' in entry.mount_point for entry in probe.mounts)


def test_eject_reports_busy_and_keeps_both_mounts(tmp_path):
    service, probe, ops = make_service(tmp_path, devices=[make_usb_device()])
    service.startup()
    target = str(tmp_path / 'audio' / 'usb' / 'ABCD-1234')
    ops.busy.add(target)

    result = service.unmount('ABCD-1234')

    assert result == {'ok': False, 'error': 'busy'}
    assert 'ABCD-1234' in service._mounts
    assert any(entry.mount_point == target for entry in probe.mounts)

    ops.busy.discard(target)
    result = service.unmount('ABCD-1234')

    assert result == {'ok': True}
    assert service._mounts == {}
    assert not any('ABCD-1234' in entry.mount_point for entry in probe.mounts)
    assert any(lazy is False for _, lazy in ops.unmount_calls)


def test_adopts_existing_mounts_without_remounting(tmp_path):
    config = make_config(tmp_path)
    source = os.path.join(config.mounts_root, 'ABCD-1234')
    target = os.path.join(config.library_target, 'ABCD-1234')
    mounts = [
        MODULE.MountEntry(source, '/dev/sdb1', '8:1', 'rw'),
        MODULE.MountEntry(target, source, '8:1', 'rw'),
    ]
    service, _, ops = make_service(
        tmp_path, devices=[make_usb_device()], mounts=mounts)

    service.startup()

    assert ops.mount_calls == []
    assert 'ABCD-1234' in service._mounts
    assert status_payload(tmp_path)['mounts'][0]['uuid'] == 'ABCD-1234'


def test_adopts_existing_library_bind_without_checking_the_device_source(tmp_path):
    config = make_config(tmp_path)
    mounts = [
        MODULE.MountEntry(
            config.library_target, 'tmpfs', '0:44', 'rw,relatime'),
    ]
    service, _, ops = make_service(tmp_path, mounts=mounts)

    service.startup()

    assert ops.bind_calls == []


def test_startup_removes_empty_leftover_service_directories(tmp_path):
    config = make_config(tmp_path)
    os.makedirs(os.path.join(config.mounts_root, 'OLD-UUID'))
    os.makedirs(os.path.join(config.library_source, 'OLD-UUID'))
    os.makedirs(os.path.join(config.library_source, 'not a uuid'))
    service, _, _ = make_service(tmp_path)

    service.startup()

    assert not os.path.exists(
        os.path.join(config.mounts_root, 'OLD-UUID'))
    assert not os.path.exists(
        os.path.join(config.library_source, 'OLD-UUID'))
    assert os.path.exists(
        os.path.join(config.library_source, 'not a uuid'))


def test_startup_removes_stale_own_mounts(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    source = os.path.join(config.mounts_root, 'OLD-UUID')
    target = os.path.join(config.library_target, 'OLD-UUID')
    mounts = [
        MODULE.MountEntry(source, '/dev/sdz1', '8:33', 'rw'),
        MODULE.MountEntry(target, source, '8:33', 'rw'),
    ]
    service, probe, ops = make_service(tmp_path, mounts=mounts)
    monkeypatch.setattr(MODULE.os.path, 'lexists', lambda path: False)

    service.startup()

    assert not any('OLD-UUID' in entry.mount_point for entry in probe.mounts)
    assert any(lazy for _, lazy in ops.unmount_calls)
    assert status_payload(tmp_path)['mounts'] == []


def test_invalid_library_target_is_rejected(tmp_path):
    config = make_config(tmp_path)
    os.makedirs(config.library_root)
    (tmp_path / 'elsewhere').mkdir()
    os.symlink(tmp_path / 'elsewhere',
               os.path.join(config.library_root, 'usb'))
    probe = FakeProbe()
    service = MODULE.UsbStorageService(
        config, provider=FakeProvider([]), ops=FakeOps(probe), probe=probe,
        logger=logging.getLogger('test-usb-storage'))

    with pytest.raises(MODULE.LibraryPathInvalid):
        service.startup()


def test_socket_contract(tmp_path):
    service, _, _ = make_service(tmp_path)
    service.startup()
    service.start_socket_server()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(tmp_path / 'usb.sock'))
            client.sendall(b'{"command": "unmount", "uuid": "UNKNOWN"}\n')
            response = json.loads(client.makefile('r').readline())

        assert response == {'ok': False, 'error': 'unknown_uuid'}
    finally:
        service.request_stop()
        service._close_socket_server()
        service.shutdown()


def test_service_unit_and_config_match_the_contract():
    root = Path(__file__).parents[2]
    unit_path = root / 'resources' / 'system' / 'phoniebox-usb-storage.service'
    unit = ConfigParser(interpolation=None)
    unit.read(unit_path)

    assert 'systemd-udevd.service' in unit['Unit']['After'].split()
    assert 'local-fs.target' in unit['Unit']['After'].split()
    assert unit['Service']['Type'] == 'simple'
    assert unit['Service']['Restart'] == 'on-failure'
    assert unit['Service']['ExecStart'] == (
        '/usr/bin/python3 /usr/local/lib/phoniebox/'
        'phoniebox_usb_storage.py --config /etc/phoniebox-usb-storage.conf')
    assert unit['Install']['WantedBy'] == 'multi-user.target'

    config = MODULE.load_config(
        str(root / 'resources' / 'system' / 'phoniebox-usb-storage.conf'))
    assert config.owner == 'pi'
    assert config.group == 'pi'
    assert config.library_target.endswith('/shared/audiofolders/usb')


def test_udev_provider_uses_a_block_monitor(monkeypatch):
    devices = []

    class FakeContext:
        def list_devices(self, subsystem=None):
            assert subsystem == 'block'
            return devices

    class FakeMonitor:
        @classmethod
        def from_netlink(cls, context):
            monitor = cls()
            monitor.context = context
            monitor.filters = {}
            return monitor

        def filter_by(self, **kwargs):
            self.filters.update(kwargs)

    monkeypatch.setitem(sys.modules, 'pyudev', SimpleNamespace(
        Context=FakeContext, Monitor=FakeMonitor))

    provider = MODULE.UdevProvider()
    monitor = provider.new_monitor()

    assert monitor.filters == {'subsystem': 'block'}
    assert provider.list_devices() == devices
