import logging
import os
import stat

import misc


def test_recursive_chmod_skips_the_excluded_tree(tmp_path):
    root = tmp_path / 'music'
    album = root / 'album'
    album.mkdir(parents=True)
    track = album / 'track.mp3'
    track.write_bytes(b'audio')
    usb = root / 'usb'
    usb_file = usb / 'ABCD-1234' / 'usb-track.mp3'
    usb_file.parent.mkdir(parents=True)
    usb_file.write_bytes(b'usb audio')
    os.chmod(track, 0o644)
    os.chmod(usb_file, 0o644)

    failures = misc.recursive_chmod(
        str(root), 0o640, 0o750, exclude_paths=[str(usb)])

    assert failures == 0
    assert stat.S_IMODE(track.stat().st_mode) == 0o640
    assert stat.S_IMODE(usb_file.stat().st_mode) == 0o644
    assert stat.S_IMODE(album.stat().st_mode) == 0o750
    assert stat.S_IMODE(usb.stat().st_mode) != 0o750


def test_recursive_chmod_continues_and_logs_failures(tmp_path, monkeypatch,
                                                     caplog):
    root = tmp_path / 'music'
    root.mkdir()
    bad = root / 'bad.mp3'
    good = root / 'good.mp3'
    bad.write_bytes(b'bad')
    good.write_bytes(b'good')
    os.chmod(good, 0o644)
    real_chmod = os.chmod

    def failing_chmod(path, mode, *args, **kwargs):
        if os.path.basename(path) == 'bad.mp3':
            raise PermissionError('not owned by the jukebox user')
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(misc.os, 'chmod', failing_chmod)
    with caplog.at_level(logging.WARNING, logger='jb.misc'):
        failures = misc.recursive_chmod(str(root), 0o640, 0o750)

    assert failures == 1
    assert stat.S_IMODE(good.stat().st_mode) == 0o640
    warnings = [
        record for record in caplog.records
        if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert '1 entries' in warnings[0].getMessage()


def test_recursive_chmod_skips_when_the_root_is_excluded(tmp_path):
    usb = tmp_path / 'music' / 'usb'
    usb.mkdir(parents=True)
    os.chmod(usb, 0o755)

    failures = misc.recursive_chmod(
        str(usb), 0o640, 0o700, exclude_paths=[str(usb)])

    assert failures == 0
    assert stat.S_IMODE(usb.stat().st_mode) == 0o755
