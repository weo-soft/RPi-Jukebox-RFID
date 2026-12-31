const offlineStatusKey = (status) => {
  if (!status) return '';
  const trackStates = status.track_states || {};
  return JSON.stringify([
    status.identity_ok ?? null,
    status.can_download ?? null,
    status.storage_available ?? null,
    status.storage_target ?? null,
    Object.keys(trackStates)
      .sort()
      .map((state) => [state, trackStates[state]]),
  ]);
};

export { offlineStatusKey };
export default offlineStatusKey;
