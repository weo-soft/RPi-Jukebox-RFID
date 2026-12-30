import { useContext, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import {
  Alert,
  Box,
  Button,
  CardActions,
  CardContent,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  FormControl,
  FormControlLabel,
  InputLabel,
  List,
  ListItem,
  ListItemText,
  MenuItem,
  Select,
  Switch,
  Typography,
} from '@mui/material';

import DeleteIcon from '@mui/icons-material/Delete';
import DownloadIcon from '@mui/icons-material/Download';
import SyncIcon from '@mui/icons-material/Sync';

import PubSubContext from '../../context/pubsub/context';
import request from '../../utils/request';
import SettingsSection from './section';

const ACTIVE_STATES = ['preparing', 'awaiting_confirmation', 'queued', 'running'];

const ERROR_KEYS = {
  busy: 'settings.jellyfin-offline.errors.busy',
  download_not_allowed: 'settings.jellyfin-offline.errors.download-not-allowed',
  identity_mismatch: 'settings.jellyfin-offline.errors.identity-mismatch',
  invalid_action: 'settings.jellyfin-offline.errors.invalid-action',
  invalid_content_uri: 'settings.jellyfin-offline.errors.invalid-content-uri',
  invalid_target: 'settings.jellyfin-offline.errors.invalid-target',
  not_confirmable: 'settings.jellyfin-offline.errors.not-confirmable',
  not_enough_space: 'settings.jellyfin-offline.errors.not-enough-space',
  not_found: 'settings.jellyfin-offline.errors.not-found',
  not_writable: 'settings.jellyfin-offline.errors.not-writable',
  storage_error: 'settings.jellyfin-offline.errors.storage-error',
  storage_unavailable: 'settings.jellyfin-offline.errors.storage-unavailable',
  target_not_empty: 'settings.jellyfin-offline.errors.target-not-empty',
  unavailable: 'settings.jellyfin-offline.errors.unavailable',
};

const formatBytes = (value) => {
  if (!Number.isFinite(value)) return '–';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`;
};

const errorText = (error) => (
  typeof error === 'string' ? error : error?.message || String(error)
);

const SettingsJellyfinOffline = () => {
  const { t } = useTranslation();
  const { state: published } = useContext(PubSubContext);
  const publishedStatus = published?.['jellyfin.offline'];
  const [status, setStatus] = useState(null);
  const [targets, setTargets] = useState(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState(null);
  const [actionError, setActionError] = useState(null);
  const [preflight, setPreflight] = useState(null);
  const [pendingTarget, setPendingTarget] = useState(null);
  const [confirmClear, setConfirmClear] = useState(false);

  const loadStatus = async () => {
    const { result, error: requestError } = await request(
      'jellyfinOfflineStatus');
    setIsLoading(false);
    if (requestError) {
      setError(errorText(requestError));
      return;
    }
    setStatus(result || {});
    setError(null);
  };

  const loadTargets = async () => {
    const { result } = await request('getJellyfinStorageTargets');
    if (result) setTargets(result);
  };

  useEffect(() => {
    setIsLoading(true);
    loadStatus();
    loadTargets();
  }, []);

  useEffect(() => {
    if (!publishedStatus) return;
    setStatus(publishedStatus);
    setIsLoading(false);
    setError(null);
  }, [publishedStatus]);

  const applyResult = async (result, requestError) => {
    if (requestError) {
      setActionError(errorText(requestError));
      return;
    }
    if (result?.ok === false) {
      const key = ERROR_KEYS[result.error];
      setActionError(key ? t(key) : result.message || result.error);
      return;
    }
    if (result) setStatus((previous) => ({ ...previous, ...result }));
    await loadStatus();
    await loadTargets();
  };

  const runAction = async (command, payload) => {
    setActionError(null);
    const { result, error: requestError } = payload === undefined
      ? await request(command)
      : await request(command, payload);
    await applyResult(result, requestError);
    return result;
  };

  const prepare = async (command) => {
    setActionError(null);
    const { result, error: requestError } = await request(command);
    if (requestError) {
      setActionError(errorText(requestError));
      return;
    }
    if (result?.ok === false) {
      const key = ERROR_KEYS[result.error];
      setActionError(key ? t(key) : result.message || result.error);
      return;
    }
    if (result) setStatus((previous) => ({ ...previous, ...result }));
    const requestEntry = (result?.requests || []).find(
      (entry) => entry.id === result?.request_id);
    setPreflight(requestEntry || { id: result?.request_id });
  };

  const confirmPreflight = async () => {
    if (!preflight?.id) return;
    const result = await runAction(
      'confirmJellyfinDownload', { request_id: preflight.id });
    if (result?.ok !== false) setPreflight(null);
  };

  const cancelRequest = async (requestId) => {
    const result = await runAction(
      'cancelJellyfinDownload', { request_id: requestId });
    if (result?.ok !== false && preflight?.id === requestId) {
      setPreflight(null);
    }
  };

  const changeTarget = async (target, action) => {
    setPendingTarget(null);
    await runAction('changeJellyfinStorageTarget', { target, action });
  };

  const handleTargetChange = (event) => {
    const target = event.target.value;
    const current = status?.storage_target || targets?.target;
    if (target === current) return;
    if ((targets?.used_bytes || 0) > 0) {
      setPendingTarget(target);
      return;
    }
    changeTarget(target, 'leave');
  };

  const handleAutoSync = async (event) => {
    await runAction('setJellyfinAutoSync', { enabled: event.target.checked });
  };

  const storageUnavailable = status && status.storage_available === false;
  const canDownload = status?.can_download !== false && !storageUnavailable;
  const requests = status?.requests || [];
  const targetOptions = targets?.targets || [];
  const currentTarget = status?.storage_target || targets?.target || 'internal';
  const preflightFree = preflight
    ? (status?.free_bytes ?? preflight.free_bytes)
    : (status?.free_bytes ?? targets?.free_bytes);
  const preflightSizeKnown = preflight?.total_bytes !== null
    && preflight?.total_bytes !== undefined;
  const insufficientSpace = preflightSizeKnown
    && Number.isFinite(preflightFree)
    && preflight.total_bytes
      + (status?.min_free_bytes ?? preflight.min_free_bytes ?? 0)
      > preflightFree;

  return (
    <SettingsSection
      id="jellyfin-offline"
      title={t('settings.jellyfin-offline.title')}
    >
      <CardContent sx={{ padding: 0 }}>
        {isLoading && <CircularProgress aria-label={t('general.loading')} />}
        {error && <Alert severity="error">{error}</Alert>}
        {storageUnavailable &&
          <Alert severity="warning">
            {t('settings.jellyfin-offline.storage-unavailable')}
            {status.storage_error &&
              ` (${t(
                ERROR_KEYS[status.storage_error]
                || 'settings.jellyfin-offline.errors.unavailable',
              )})`
            }
          </Alert>
        }
        {status && status.identity_ok === false &&
          <Alert severity="warning">
            {t('settings.jellyfin-offline.identity-mismatch')}
          </Alert>
        }
        {status && status.can_download === false &&
          <Alert severity="warning">
            {t('settings.jellyfin-offline.can-download-false')}
          </Alert>
        }
        {actionError &&
          <Alert
            onClose={() => setActionError(null)}
            severity="error"
            sx={{ marginBottom: 1 }}
          >
            {actionError}
          </Alert>
        }
        {status && <>
          <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 2, marginBottom: 1 }}>
            <Typography variant="contentBody">
              {t('settings.jellyfin-offline.used', {
                size: formatBytes(status.used_bytes),
              })}
            </Typography>
            <Typography variant="contentBody">
              {t('settings.jellyfin-offline.free', {
                size: formatBytes(status.free_bytes),
              })}
            </Typography>
            <Typography variant="contentBody">
              {t('settings.jellyfin-offline.min-free', {
                size: formatBytes(status.min_free_bytes),
              })}
            </Typography>
            <Typography variant="contentBody">
              {t('settings.jellyfin-offline.complete', {
                count: status.track_states?.complete || 0,
              })}
            </Typography>
            <Typography variant="contentBody">
              {t('settings.jellyfin-offline.stale', {
                count: status.track_states?.stale || 0,
              })}
            </Typography>
          </Box>
          <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 2, alignItems: 'center', marginBottom: 1 }}>
            <FormControl disabled={targetOptions.length === 0} size="small">
              <InputLabel id="jellyfin-offline-target-label">
                {t('settings.jellyfin-offline.target')}
              </InputLabel>
              <Select
                label={t('settings.jellyfin-offline.target')}
                labelId="jellyfin-offline-target-label"
                onChange={handleTargetChange}
                value={currentTarget}
              >
                {targetOptions.length === 0 &&
                  <MenuItem value={currentTarget}>{currentTarget}</MenuItem>
                }
                {targetOptions.map((target) => (
                  <MenuItem key={target.target} value={target.target}>
                    {target.target === 'internal'
                      ? t('settings.jellyfin-offline.target-internal')
                      : target.label || target.target}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
            <FormControlLabel
              control={(
                <Switch
                  checked={Boolean(status.auto_sync_cards)}
                  onChange={handleAutoSync}
                />
              )}
              label={t('settings.jellyfin-offline.auto-sync')}
            />
          </Box>
          <Alert severity="info" sx={{ marginBottom: 1 }}>
            {t('settings.jellyfin-offline.auto-sync-hint')}
          </Alert>
          <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, marginBottom: 1 }}>
            <Button
              disabled={!canDownload}
              onClick={() => prepare('prepareJellyfinCards')}
              startIcon={<DownloadIcon />}
              variant="outlined"
            >
              {t('settings.jellyfin-offline.download-cards')}
            </Button>
            <Button
              disabled={!canDownload}
              onClick={() => prepare('prepareJellyfinLibrary')}
              startIcon={<DownloadIcon />}
              variant="outlined"
            >
              {t('settings.jellyfin-offline.download-library')}
            </Button>
            <Button
              onClick={() => runAction('verifyJellyfinOffline')}
              startIcon={<SyncIcon />}
              variant="outlined"
            >
              {t('settings.jellyfin-offline.verify')}
            </Button>
            <Button
              color="error"
              onClick={() => setConfirmClear(true)}
              startIcon={<DeleteIcon />}
              variant="outlined"
            >
              {t('settings.jellyfin-offline.clear')}
            </Button>
          </Box>
          <Typography variant="h3" sx={{ marginTop: 1 }}>
            {t('settings.jellyfin-offline.requests')}
          </Typography>
          {requests.length === 0
            ? <Typography variant="contentBody">
                {t('settings.jellyfin-offline.no-requests')}
              </Typography>
            : <List dense disablePadding>
                {requests.map((entry) => (
                  <ListItem
                    key={entry.id}
                    disableGutters
                    secondaryAction={ACTIVE_STATES.includes(entry.state) && (
                      <Button
                        onClick={() => cancelRequest(entry.id)}
                        size="small"
                        variant="outlined"
                      >
                        {t('general.buttons.cancel')}
                      </Button>
                    )}
                  >
                    <ListItemText
                      primary={t(
                        `settings.jellyfin-offline.request-kind.${entry.kind}`,
                        { defaultValue: entry.kind },
                      )}
                      secondary={[
                        t(
                          `settings.jellyfin-offline.request-state.${entry.state}`,
                          { defaultValue: entry.state },
                        ),
                        `${entry.done_items || 0}/${entry.total_items || 0}`,
                        entry.error,
                      ].filter(Boolean).join(' · ')}
                    />
                    {entry.state === 'awaiting_confirmation' &&
                      <Button
                        onClick={() => setPreflight(entry)}
                        size="small"
                        variant="contained"
                      >
                        {t('settings.jellyfin-offline.open-preflight')}
                      </Button>
                    }
                  </ListItem>
                ))}
              </List>
          }
        </>}
      </CardContent>
      <CardActions sx={{ justifyContent: 'flex-end' }}>
        <Button onClick={() => { loadStatus(); loadTargets(); }} variant="outlined">
          {t('settings.jellyfin-offline.refresh')}
        </Button>
      </CardActions>
      <Dialog
        onClose={() => setPreflight(null)}
        open={Boolean(preflight)}
      >
        <DialogTitle>{t('settings.jellyfin-offline.preflight-title')}</DialogTitle>
        <DialogContent>
          <DialogContentText>
            {t('settings.jellyfin-offline.preflight-count', {
              count: preflight?.total_items ?? 0,
            })}
          </DialogContentText>
          <DialogContentText>
            {preflightSizeKnown
              ? t('settings.jellyfin-offline.preflight-size', {
                  size: formatBytes(preflight.total_bytes),
                })
              : t('settings.jellyfin-offline.preflight-size-unknown')
            }
          </DialogContentText>
          <DialogContentText>
            {t('settings.jellyfin-offline.preflight-free', {
              size: formatBytes(preflightFree),
            })}
          </DialogContentText>
          {insufficientSpace &&
            <Alert severity="error" sx={{ marginTop: 1 }}>
              {t('settings.jellyfin-offline.preflight-no-space')}
            </Alert>
          }
          {status?.can_download === false &&
            <Alert severity="warning" sx={{ marginTop: 1 }}>
              {t('settings.jellyfin-offline.preflight-no-permission')}
            </Alert>
          }
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setPreflight(null)}>
            {t('general.buttons.cancel')}
          </Button>
          <Button
            disabled={insufficientSpace || storageUnavailable
              || status?.can_download === false}
            onClick={confirmPreflight}
            variant="contained"
          >
            {t('settings.jellyfin-offline.confirm')}
          </Button>
        </DialogActions>
      </Dialog>
      <Dialog
        onClose={() => setPendingTarget(null)}
        open={Boolean(pendingTarget)}
      >
        <DialogTitle>
          {t('settings.jellyfin-offline.target-dialog-title')}
        </DialogTitle>
        <DialogContent>
          <DialogContentText>
            {t('settings.jellyfin-offline.target-dialog-text')}
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button color="error" onClick={() => changeTarget(pendingTarget, 'delete')}>
            {t('settings.jellyfin-offline.delete')}
          </Button>
          <Button onClick={() => changeTarget(pendingTarget, 'leave')}>
            {t('settings.jellyfin-offline.leave')}
          </Button>
          <Button onClick={() => changeTarget(pendingTarget, 'migrate')} variant="contained">
            {t('settings.jellyfin-offline.migrate')}
          </Button>
          <Button onClick={() => setPendingTarget(null)}>
            {t('general.buttons.cancel')}
          </Button>
        </DialogActions>
      </Dialog>
      <Dialog
        onClose={() => setConfirmClear(false)}
        open={confirmClear}
      >
        <DialogTitle>{t('settings.jellyfin-offline.clear-title')}</DialogTitle>
        <DialogContent>
          <DialogContentText>
            {t('settings.jellyfin-offline.clear-text')}
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirmClear(false)}>
            {t('general.buttons.cancel')}
          </Button>
          <Button
            color="error"
            onClick={async () => {
              setConfirmClear(false);
              await runAction('clearJellyfinOffline');
            }}
            variant="contained"
          >
            {t('settings.jellyfin-offline.clear-confirm')}
          </Button>
        </DialogActions>
      </Dialog>
    </SettingsSection>
  );
};

export default SettingsJellyfinOffline;
