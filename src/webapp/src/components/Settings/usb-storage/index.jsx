import { useContext, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import {
  Alert,
  Box,
  Button,
  CardActions,
  CardContent,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  Divider,
  IconButton,
  List,
  ListItem,
  ListItemText,
  Tooltip,
  Typography,
} from '@mui/material';

import EjectIcon from '@mui/icons-material/Eject';

import SettingsSection from '../section';
import PubSubContext from '../../../context/pubsub/context';
import request from '../../../utils/request';

const ERROR_KEYS = {
  busy: 'settings.usb-storage.errors.busy',
  invalid_response: 'settings.usb-storage.errors.invalid-response',
  invalid_uuid: 'settings.usb-storage.errors.invalid-uuid',
  service_unavailable: 'settings.usb-storage.errors.service-unavailable',
  unknown_uuid: 'settings.usb-storage.errors.unknown-uuid',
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

const SettingsUsbStorage = () => {
  const { t } = useTranslation();
  const { state: published } = useContext(PubSubContext);
  const publishedStatus = published?.['usb.storage'];
  const [status, setStatus] = useState(null);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState(null);
  const [actionError, setActionError] = useState(null);
  const [confirmMount, setConfirmMount] = useState(null);
  const [isEjecting, setIsEjecting] = useState(false);

  const loadStatus = async () => {
    setIsLoading(true);
    setLoadError(null);
    const { result, error } = await request('getUsbStorageStatus');
    setIsLoading(false);
    if (error) {
      setLoadError(errorText(error));
      return;
    }
    setStatus(result || {});
  };

  useEffect(() => {
    loadStatus();
  }, []);

  useEffect(() => {
    if (!publishedStatus) return;
    setStatus(publishedStatus);
    setIsLoading(false);
    setLoadError(null);
  }, [publishedStatus]);

  const handleEject = async () => {
    if (!confirmMount) return;
    const mount = confirmMount;
    setIsEjecting(true);
    setActionError(null);
    const { result, error } = await request('unmountUsbStorage', {
      uuid: mount.uuid,
    });
    setIsEjecting(false);
    setConfirmMount(null);
    if (error) {
      setActionError(errorText(error));
      return;
    }
    if (!result?.ok) {
      setActionError(t(
        ERROR_KEYS[result?.error] || 'settings.usb-storage.errors.unmount-failed',
      ));
      return;
    }
    await loadStatus();
  };

  const mounts = status?.mounts || [];
  const errors = status?.errors || [];

  return (
    <SettingsSection id="usb-storage" title={t('settings.usb-storage.title')}>
      <CardContent sx={{ padding: 0 }}>
        {isLoading && <CircularProgress aria-label={t('general.loading')} />}
        {loadError && (
          <Alert severity="error">{loadError}</Alert>
        )}
        {status && !status.service_available && !isLoading && (
          <Alert severity="warning">
            {status.configuration_mismatch
              ? t('settings.usb-storage.configuration-mismatch')
              : t('settings.usb-storage.service-unavailable')}
          </Alert>
        )}
        {actionError && (
          <Alert onClose={() => setActionError(null)} severity="error">
            {actionError}
          </Alert>
        )}
        {errors.length > 0 && (
          <Alert severity="warning">
            <Typography component="strong">
              {t('settings.usb-storage.errors.heading')}
            </Typography>
            <Box component="ul" sx={{ margin: 0, paddingLeft: 2 }}>
              {errors.map(error => <li key={error}>{error}</li>)}
            </Box>
          </Alert>
        )}
        {status?.service_available && mounts.length === 0 && (
          <Typography color="text.secondary">
            {t('settings.usb-storage.no-devices')}
          </Typography>
        )}
        {mounts.length > 0 && (
          <>
            <Typography component="h3" variant="subtitle1">
              {t('settings.usb-storage.mounts')}
            </Typography>
            <List aria-label={t('settings.usb-storage.mounts')}>
              {mounts.map((mount, index) => {
                const label = mount.label || mount.uuid;
                const used = Math.max(
                  0,
                  Number(mount.size_bytes || 0) - Number(mount.free_bytes || 0),
                );
                return (
                  <ListItem
                    divider={index < mounts.length - 1}
                    key={mount.uuid}
                    secondaryAction={(
                      <Tooltip title={t('settings.usb-storage.eject', { label })}>
                        <IconButton
                          aria-label={t(
                            'settings.usb-storage.eject', { label })}
                          color="error"
                          onClick={() => {
                            setActionError(null);
                            setConfirmMount(mount);
                          }}
                        >
                          <EjectIcon />
                        </IconButton>
                      </Tooltip>
                    )}
                  >
                    <ListItemText
                      primary={(
                        <Box sx={{ alignItems: 'center', display: 'flex', gap: 1 }}>
                          <span>{label}</span>
                          {mount.read_only && (
                            <Chip
                              label={t('settings.usb-storage.read-only')}
                              size="small"
                            />
                          )}
                        </Box>
                      )}
                      secondary={(
                        <>
                          <span>{mount.uuid}</span>
                          <span>{` · ${mount.fs_type || ''}`}</span>
                          <span>{` · ${t('settings.usb-storage.used')} ${formatBytes(used)} / ${formatBytes(Number(mount.size_bytes))}`}</span>
                          <span>{` · ${t('settings.usb-storage.free')} ${formatBytes(Number(mount.free_bytes))}`}</span>
                        </>
                      )}
                    />
                  </ListItem>
                );
              })}
            </List>
          </>
        )}
      </CardContent>
      <Divider />
      <CardActions>
        <Button disabled={isLoading} onClick={loadStatus}>
          {t('settings.usb-storage.refresh')}
        </Button>
      </CardActions>
      <Dialog
        aria-labelledby="usb-eject-title"
        fullWidth
        maxWidth="sm"
        onClose={isEjecting ? undefined : () => setConfirmMount(null)}
        open={Boolean(confirmMount)}
      >
        <DialogTitle id="usb-eject-title">
          {t('settings.usb-storage.eject-title')}
        </DialogTitle>
        <DialogContent>
          <DialogContentText>
            {t('settings.usb-storage.eject-confirm', {
              label: confirmMount?.label || confirmMount?.uuid || '',
            })}
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button
            disabled={isEjecting}
            onClick={() => setConfirmMount(null)}
          >
            {t('general.buttons.cancel')}
          </Button>
          <Button
            color="error"
            disabled={isEjecting}
            onClick={handleEject}
            variant="contained"
          >
            {isEjecting
              ? t('settings.usb-storage.ejecting')
              : t('settings.usb-storage.eject-action')}
          </Button>
        </DialogActions>
      </Dialog>
    </SettingsSection>
  );
};

export default SettingsUsbStorage;
