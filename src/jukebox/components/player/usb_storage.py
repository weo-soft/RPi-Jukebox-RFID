"""Core-side facade for the phoniebox USB storage service.

The root service mounts and unmounts the media. This manager polls its status
file, exposes it through the ``player.usb_storage`` RPC namespace and asks the
MPD backend for a path-specific library update when the mount set changes.
"""

import json
import logging
import os
import re
import socket
import threading
import time

import components.player
import jukebox.cfghandler
import jukebox.plugs as plugs
import jukebox.publishing as publishing

logger = logging.getLogger('jb.player.usb_storage')
cfg = jukebox.cfghandler.get_handler('jukebox')

DEFAULT_POLL_INTERVAL_SECONDS = 2.0
DEFAULT_DEBOUNCE_SECONDS = 2.0
DEFAULT_STATUS_FILE = '/run/phoniebox-usb-storage.json'
DEFAULT_SOCKET_PATH = '/run/phoniebox-usb-storage.sock'
USB_STORAGE_TOPIC = 'usb.storage'
UUID_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')
MAX_SOCKET_RESPONSE_BYTES = 4096
SOCKET_TIMEOUT_SECONDS = 5.0


def _inside(path, root):
    return path == root or path.startswith(root + os.sep)


def valid_uuid(uuid):
    return isinstance(uuid, str) and bool(UUID_PATTERN.match(uuid))


def send_socket_request(socket_path, payload, timeout=SOCKET_TIMEOUT_SECONDS):
    """Send one JSON request to the storage service socket."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(socket_path)
        connection.sendall(json.dumps(payload).encode('utf-8') + b'\n')
        data = b''
        while b'\n' not in data and len(data) < MAX_SOCKET_RESPONSE_BYTES:
            chunk = connection.recv(MAX_SOCKET_RESPONSE_BYTES)
            if not chunk:
                break
            data += chunk
    try:
        parsed = json.loads(data.split(b'\n', 1)[0].decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {'ok': False, 'error': 'invalid_response'}
    if not isinstance(parsed, dict):
        return {'ok': False, 'error': 'invalid_response'}
    return parsed


class UsbStorageManager:
    """Poll the root service status and expose safe USB operations."""

    def __init__(self, *, status_file, socket_path, mount_root,
                 poll_interval_seconds=DEFAULT_POLL_INTERVAL_SECONDS,
                 debounce_seconds=DEFAULT_DEBOUNCE_SECONDS,
                 update_callback=None, socket_request=None,
                 clock=time.monotonic):
        self._status_file = status_file
        self._socket_path = socket_path
        self._mount_root = (os.path.normpath(mount_root)
                            if mount_root else None)
        self._poll_interval = max(0.05, float(poll_interval_seconds))
        self._debounce = max(0.0, float(debounce_seconds))
        self._update_callback = update_callback
        self._socket_request = socket_request or send_socket_request
        self._clock = clock
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._known_mounts = {}
        self._service_available = False
        self._configuration_mismatch = False
        self._errors = []
        self._pending_paths = set()
        self._pending_deadline = None
        self._last_published_status = None

    # -- lifecycle -----------------------------------------------------

    def start(self):
        self._stop.clear()
        self.poll_once()
        self._thread = threading.Thread(
            target=self._run, name='usb-storage-manager', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _run(self):
        while not self._stop.is_set():
            with self._lock:
                wait = self._poll_interval
                if self._pending_deadline is not None:
                    wait = min(
                        wait,
                        max(0.05, self._pending_deadline - self._clock()))
            if self._stop.wait(wait):
                return
            self.poll_once()

    # -- polling -------------------------------------------------------

    def poll_once(self):
        """Read the status file, diff the mounts and run due updates."""
        updates = []
        with self._lock:
            updates.extend(self._take_due_updates(self._clock()))
            self._refresh_status()
            updates.extend(self._take_due_updates(self._clock()))
            status = self._build_status()
        self._publish(status)
        if updates:
            self._run_updates(updates)
        return status

    def _refresh_status(self):
        if self._mount_root is None:
            self._mark_unavailable('configuration_mismatch', True)
            return
        payload = self._read_status()
        if payload is None:
            self._mark_unavailable(None, False)
            return
        if payload == 'invalid':
            self._mark_unavailable('status_invalid', False)
            return
        mounts, mismatch, errors = self._parse_status(payload)
        if mismatch:
            self._mark_unavailable('configuration_mismatch', True)
            return
        self._service_available = True
        self._configuration_mismatch = False
        self._errors = errors
        self._apply_mounts(mounts)

    def _mark_unavailable(self, error, mismatch):
        self._service_available = False
        self._configuration_mismatch = mismatch
        self._errors = [error] if error else []
        self._apply_mounts({})

    def _read_status(self):
        try:
            with open(self._status_file, encoding='utf-8') as stream:
                return json.load(stream)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            logger.warning('Could not read USB status file %s',
                           self._status_file)
            return 'invalid'

    def _parse_status(self, payload):
        if not isinstance(payload, dict):
            return {}, False, ['status_invalid']
        raw_mounts = payload.get('mounts')
        if not isinstance(raw_mounts, list):
            return {}, False, ['status_invalid']
        mounts = {}
        errors = [str(error) for error in payload.get('errors', [])
                  if isinstance(payload.get('errors'), list)]
        for raw in raw_mounts:
            if not isinstance(raw, dict):
                continue
            uuid = raw.get('uuid')
            mount_point = raw.get('mount_point')
            if not valid_uuid(uuid) or not isinstance(mount_point, str):
                continue
            if not _inside(os.path.normpath(mount_point), self._mount_root):
                return {}, True, ['configuration_mismatch']
            if not os.path.ismount(mount_point):
                errors.append(f'not_mounted:{uuid}')
                continue
            mounts[uuid] = dict(raw)
        return mounts, False, errors

    def _apply_mounts(self, mounts):
        old_uuids = set(self._known_mounts)
        new_uuids = set(mounts)
        added = new_uuids - old_uuids
        removed = old_uuids - new_uuids
        if added or removed:
            if removed:
                self._pending_paths.add('usb')
            for uuid in added:
                self._pending_paths.add(f'usb/{uuid}')
            self._pending_deadline = self._clock() + self._debounce
        self._known_mounts = mounts

    def _take_due_updates(self, now):
        if not self._pending_paths or self._pending_deadline is None:
            return []
        if now < self._pending_deadline:
            return []
        pending = self._pending_paths
        self._pending_paths = set()
        self._pending_deadline = None
        if 'usb' in pending:
            return ['usb']
        return sorted(pending)

    def _run_updates(self, paths):
        if self._update_callback is None:
            logger.debug('No update callback configured for USB storage')
            return
        for path in paths:
            try:
                self._update_callback(path)
            except (TypeError, NotImplementedError):
                logger.debug('Path update %s unsupported; using full update',
                             path)
                self._full_update()
            except Exception as error:
                logger.warning('USB path update %s failed: %s', path, error)
                self._full_update()

    def _full_update(self):
        try:
            self._update_callback(None)
        except Exception:
            logger.exception('Full MPD update after USB change failed')

    # -- public status and actions -------------------------------------

    @plugs.tag
    def get_status(self):
        with self._lock:
            return self._build_status()

    def _build_status(self):
        return {
            'service_available': self._service_available,
            'mounts': [dict(self._known_mounts[uuid])
                       for uuid in sorted(self._known_mounts)],
            'errors': list(self._errors),
            'mount_root': self._mount_root,
            'poll_interval_seconds': self._poll_interval,
            'debounce_seconds': self._debounce,
            'configuration_mismatch': self._configuration_mismatch,
        }

    @plugs.tag
    def unmount(self, uuid):
        if not valid_uuid(uuid):
            return {'ok': False, 'error': 'invalid_uuid'}
        with self._lock:
            if not self._service_available:
                return {'ok': False, 'error': 'service_unavailable'}
            if uuid not in self._known_mounts:
                return {'ok': False, 'error': 'unknown_uuid'}
        try:
            response = self._socket_request(
                self._socket_path, {'command': 'unmount', 'uuid': uuid})
        except OSError as error:
            logger.warning('USB storage socket failed: %s', error)
            return {'ok': False, 'error': 'service_unavailable'}
        if not isinstance(response, dict):
            return {'ok': False, 'error': 'invalid_response'}
        if response.get('ok'):
            self.poll_once()
        return response

    def _publish(self, status):
        if status == self._last_published_status:
            return
        try:
            publishing.get_publisher().send(USB_STORAGE_TOPIC, status)
        except Exception:
            logger.debug('Could not publish USB storage status', exc_info=True)
            return
        self._last_published_status = status


def configure_usb_storage(plugin_module_name, player_ctrl):
    """Create, register and start the USB storage manager."""
    status_file = cfg.setndefault(
        'usb_storage', 'status_file', value=DEFAULT_STATUS_FILE)
    socket_path = cfg.setndefault(
        'usb_storage', 'socket_path', value=DEFAULT_SOCKET_PATH)
    poll_interval = cfg.setndefault(
        'usb_storage', 'poll_interval_seconds',
        value=DEFAULT_POLL_INTERVAL_SECONDS)
    debounce = cfg.setndefault(
        'usb_storage', 'debounce_seconds', value=DEFAULT_DEBOUNCE_SECONDS)
    music_library_path = components.player.get_music_library_path()
    mount_root = (os.path.join(music_library_path, 'usb')
                  if music_library_path else None)
    manager = UsbStorageManager(
        status_file=status_file,
        socket_path=socket_path,
        mount_root=mount_root,
        poll_interval_seconds=poll_interval,
        debounce_seconds=debounce,
        update_callback=player_ctrl.update,
    )
    plugs.register(
        manager, name='usb_storage', package=plugs.loaded_as(plugin_module_name))
    manager.start()
    return manager
