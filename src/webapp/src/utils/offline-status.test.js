import { expect, test } from 'vitest';

import { offlineStatusKey } from './offline-status';

const status = (overrides = {}) => ({
  identity_ok: true,
  can_download: true,
  storage_available: true,
  storage_target: 'usb:stick',
  track_states: { queued: 0, downloading: 0, complete: 2 },
  used_bytes: 100,
  free_bytes: 1000,
  requests: [{ id: 1, done_items: 1 }],
  ...overrides,
});

test('the key ignores status fields that do not change offline availability', () => {
  const first = offlineStatusKey(status());
  const second = offlineStatusKey(status({
    used_bytes: 200,
    free_bytes: 900,
    requests: [{ id: 1, done_items: 2 }],
  }));

  expect(second).toBe(first);
});

test('the key changes with track states, permissions and storage', () => {
  const first = offlineStatusKey(status());

  expect(offlineStatusKey(status({
    track_states: { queued: 0, downloading: 0, complete: 3 },
  }))).not.toBe(first);
  expect(offlineStatusKey(status({ can_download: false }))).not.toBe(first);
  expect(offlineStatusKey(status({ identity_ok: false }))).not.toBe(first);
  expect(offlineStatusKey(status({ storage_available: false }))).not.toBe(first);
  expect(offlineStatusKey(status({ storage_target: 'usb:other' }))).not.toBe(first);
});

test('the key is empty without a status', () => {
  expect(offlineStatusKey(null)).toBe('');
  expect(offlineStatusKey(undefined)).toBe('');
});
