import { useEffect, useRef, useState } from 'react';

import offlineStatusKey from '../utils/offline-status';

/*
 * The offline status is published every second with changing byte counters.
 * Consumers reload their data when the offline availability of albums or
 * tracks changes, not on every status update.
 */
const useOfflineStatusVersion = (status) => {
  const key = offlineStatusKey(status);
  const previousKey = useRef(key);
  const [version, setVersion] = useState(0);

  useEffect(() => {
    if (previousKey.current === key) return;
    previousKey.current = key;
    setVersion((value) => value + 1);
  }, [key]);

  return version;
};

export default useOfflineStatusVersion;
