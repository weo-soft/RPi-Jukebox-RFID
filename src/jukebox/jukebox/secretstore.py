"""Atomic per-provider storage for long-lived credentials.

Every provider has one JSON file in the configured secrets directory. Values
are stored as strings and are only ever returned on request; callers must keep
them out of logs, RPC responses and published state.
"""

import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path

logger = logging.getLogger('jb.secretstore')

DEFAULT_SECRETS_PATH = '../../shared/secrets'
PROVIDER_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]*$')

_locks = {}
_locks_guard = threading.Lock()


def _lock_for(file_path):
    with _locks_guard:
        lock = _locks.get(file_path)
        if lock is None:
            lock = threading.Lock()
            _locks[file_path] = lock
        return lock


class SecretStore:
    """Read and write secrets for one provider."""

    def __init__(self, provider, base_path):
        if not isinstance(provider, str) or not PROVIDER_PATTERN.match(provider):
            raise ValueError(f'Invalid secret provider: {provider!r}')
        self.provider = provider
        self.base_path = Path(base_path).expanduser()
        self.path = self.base_path / f'{provider}.json'
        self._lock = _lock_for(self.path.resolve())

    def get(self, key):
        """Return the stored secret for key, or None when it is absent."""
        if not isinstance(key, str) or not key:
            return None
        with self._lock:
            return self._read().get(key)

    def set(self, key, value):
        """Store value for key, creating or replacing the provider file."""
        if not isinstance(key, str) or not key:
            raise ValueError('Secret key must be a non-empty string')
        if not isinstance(value, str):
            raise TypeError('Secret value must be a string')
        with self._lock:
            payload = self._read()
            payload[key] = value
            self._write(payload)

    def delete(self, key):
        with self._lock:
            payload = self._read()
            if key not in payload:
                return
            del payload[key]
            self._write(payload)

    def has(self, key):
        return self.get(key) is not None

    def _read(self):
        try:
            with self.path.open(encoding='utf-8') as stream:
                payload = json.load(stream)
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as error:
            logger.warning(
                "Could not read secret store '%s': %s", self.path, error)
            return {}
        if not isinstance(payload, dict):
            logger.warning(
                "Secret store '%s' does not contain a JSON object", self.path)
            return {}
        return payload

    def _write(self, payload):
        self.base_path.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.base_path, 0o700)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix='.' + self.path.name + '.', dir=self.base_path)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                json.dump(payload, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_name, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass
            raise


def get_secret_store(provider):
    """Return a store below the configured ``secrets.path`` directory."""
    import jukebox.cfghandler

    cfg = jukebox.cfghandler.get_handler('jukebox')
    base_path = cfg.setndefault(
        'secrets', 'path', value=DEFAULT_SECRETS_PATH)
    return SecretStore(provider, base_path)
