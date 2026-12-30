import {
  describe,
  expect,
  test,
} from 'vitest';

import {
  COVER_RETRY_MAX_MS,
  COVER_RETRY_MIN_MS,
  nextCoverRetryDelay,
} from './useCoverArt';

describe('nextCoverRetryDelay', () => {
  test('starts at one second', () => {
    expect(nextCoverRetryDelay(null, 0)).toBe(COVER_RETRY_MIN_MS);
  });

  test('doubles the previous delay up to one minute', () => {
    expect(nextCoverRetryDelay(null, 1000)).toBe(2000);
    expect(nextCoverRetryDelay(null, 16000)).toBe(32000);
    expect(nextCoverRetryDelay(null, 32000)).toBe(COVER_RETRY_MAX_MS);
  });

  test('honors a longer retry_after from the backend', () => {
    expect(nextCoverRetryDelay({ retry_after: 5 }, 1000)).toBe(5000);
    expect(nextCoverRetryDelay({ retry_after: 120 }, 1000))
      .toBe(COVER_RETRY_MAX_MS);
  });

  test('never waits less than one second or more than one minute', () => {
    expect(nextCoverRetryDelay({ retry_after: 0.2 }, 0))
      .toBe(COVER_RETRY_MIN_MS);
    expect(nextCoverRetryDelay({ retry_after: 120 }, 60000))
      .toBe(COVER_RETRY_MAX_MS);
  });
});
