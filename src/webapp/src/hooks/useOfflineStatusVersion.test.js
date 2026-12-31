import { renderHook } from '@testing-library/react';
import { expect, test } from 'vitest';

import useOfflineStatusVersion from './useOfflineStatusVersion';

const status = (overrides = {}) => ({
  identity_ok: true,
  can_download: true,
  storage_available: true,
  storage_target: 'usb:stick',
  track_states: { complete: 1 },
  used_bytes: 100,
  free_bytes: 1000,
  ...overrides,
});

test('the version increments only when offline availability changes', () => {
  const { result, rerender } = renderHook(
    ({ value }) => useOfflineStatusVersion(value),
    { initialProps: { value: status() } },
  );

  expect(result.current).toBe(0);

  rerender({ value: status({ used_bytes: 200, free_bytes: 900 }) });
  expect(result.current).toBe(0);

  rerender({ value: status({ track_states: { complete: 2 } }) });
  expect(result.current).toBe(1);

  rerender({ value: status({ track_states: { complete: 2 }, used_bytes: 300 }) });
  expect(result.current).toBe(1);
});
