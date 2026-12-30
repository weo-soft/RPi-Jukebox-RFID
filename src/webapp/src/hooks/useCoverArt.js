import { useEffect, useMemo, useState } from 'react';

import request from '../utils/request';

export const COVER_RETRY_MIN_MS = 1000;
export const COVER_RETRY_MAX_MS = 60000;

export function nextCoverRetryDelay(result, previousDelay = 0) {
  const retryAfter = Number(result?.retry_after);
  const serverDelay = Number.isFinite(retryAfter) && retryAfter > 0
    ? retryAfter * 1000
    : 0;
  const exponential = Math.max(COVER_RETRY_MIN_MS, previousDelay * 2);
  return Math.min(Math.max(exponential, serverDelay), COVER_RETRY_MAX_MS);
}

/**
 * Resolve one cover through the structured cover API.
 *
 * A ready result provides the URL directly. Pending and error results are
 * polled while the component is mounted, at least one second apart and with
 * exponential backoff up to one minute. A missing cover stops polling.
 */
const useCoverArt = ({
  command,
  args,
  enabled,
  initialUrl,
}) => {
  const argsKey = JSON.stringify(args || {});
  const stableArgs = useMemo(() => JSON.parse(argsKey), [argsKey]);
  const [cover, setCover] = useState(
    () => (enabled && initialUrl ? initialUrl : null),
  );
  const [state, setState] = useState(() => {
    if (!enabled) return 'missing';
    return initialUrl ? 'ready' : 'loading';
  });

  useEffect(() => {
    let cancelled = false;
    let timer;
    let delay = 0;

    if (!enabled) {
      setCover(null);
      setState('missing');
      return () => {};
    }
    if (initialUrl) {
      setCover(initialUrl);
      setState('ready');
      return () => {};
    }

    setCover(null);
    setState('loading');

    const load = async () => {
      const { result, error } = await request(command, stableArgs);
      if (cancelled) return;
      if (!error && result?.state === 'ready' && result.url) {
        setCover(result.url);
        setState('ready');
        return;
      }
      if (!error && (!result || result.state === 'missing')) {
        setCover(null);
        setState('missing');
        return;
      }
      delay = nextCoverRetryDelay(error ? null : result, delay);
      timer = setTimeout(load, delay);
    };

    load();

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [command, enabled, initialUrl, stableArgs]);

  return { cover, state };
};

export default useCoverArt;
