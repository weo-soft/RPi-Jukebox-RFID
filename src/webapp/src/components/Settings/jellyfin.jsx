import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import {
  Alert,
  Box,
  Button,
  CardActions,
  CardContent,
  CircularProgress,
  FormControlLabel,
  Grid,
  InputAdornment,
  Switch,
  TextField,
  Tooltip,
} from '@mui/material';

import SettingsSection from './section';

import LockIcon from '@mui/icons-material/Lock';
import SaveIcon from '@mui/icons-material/Save';
import WifiTetheringIcon from '@mui/icons-material/WifiTethering';

import request from '../../utils/request';

const EMPTY_CONNECTION_TEST = {
  testing: false,
  error: null,
  result: null,
};

const SettingsJellyfin = () => {
  const { t } = useTranslation();
  const [settings, setSettings] = useState(null);
  const [form, setForm] = useState({});
  const [isLoading, setIsLoading] = useState(true);
  const [isSaving, setIsSaving] = useState(false);
  const [connectionTests, setConnectionTests] = useState({
    host: { ...EMPTY_CONNECTION_TEST },
    fallback_host: { ...EMPTY_CONNECTION_TEST },
  });
  const [error, setError] = useState(null);
  const [success, setSuccess] = useState(false);

  const loadSettings = async () => {
    setIsLoading(true);
    setError(null);
    const { result, error: requestError } = await request('getJellyfinSettings');
    if (requestError) {
      setError(typeof requestError === 'string'
        ? requestError
        : requestError.message);
      setIsLoading(false);
      return;
    }
    const loaded = result || {};
    setSettings(loaded);
    setForm({
      enabled: Boolean(loaded.enabled),
      host: loaded.host || '',
      fallback_host: loaded.fallback_host || '',
      username: loaded.username || '',
      // The secret is never pre-filled: the backend only reports whether a
      // password is stored (has_password).
      password: '',
      catalog_cache_ttl: loaded.catalog_cache_ttl ?? 300,
      request_timeout: loaded.request_timeout ?? 30,
    });
    setIsLoading(false);
  };

  useEffect(() => {
    loadSettings();
  }, []);

  const setConnectionTest = (field, update) => {
    setConnectionTests((previous) => ({
      ...previous,
      [field]: { ...previous[field], ...update },
    }));
  };

  const handleChange = (key) => (event) => {
    setForm((previous) => ({
      ...previous,
      [key]: event.target.type === 'checkbox'
        ? event.target.checked
        : event.target.value,
    }));
    setSuccess(false);
    if (key === 'host' || key === 'fallback_host') {
      setConnectionTest(key, { ...EMPTY_CONNECTION_TEST });
    }
  };

  const handleTestConnection = (field) => async () => {
    setConnectionTest(field, {
      testing: true,
      error: null,
      result: null,
    });
    const { result, error: requestError } = await request(
      'testJellyfinConnection',
      { host: String(form[field] || '').trim() },
    );
    if (requestError) {
      setConnectionTest(field, {
        testing: false,
        error: typeof requestError === 'string'
          ? requestError
          : requestError.message,
        result: null,
      });
      return;
    }
    setConnectionTest(field, {
      testing: false,
      error: null,
      result: result || { found: false, url: null, candidates: [] },
    });
  };

  const handleAdoptFoundAddress = (field) => () => {
    const url = connectionTests[field]?.result?.url;
    if (url) {
      setForm((previous) => ({ ...previous, [field]: url }));
      setSuccess(false);
    }
  };

  const handleSave = async () => {
    setIsSaving(true);
    setError(null);
    setSuccess(false);

    const payload = {
      enabled: Boolean(form.enabled),
      host: String(form.host || '').trim(),
      fallback_host: String(form.fallback_host || '').trim(),
      username: String(form.username || '').trim(),
      catalog_cache_ttl: Number(form.catalog_cache_ttl),
      request_timeout: Number(form.request_timeout),
    };
    // The password is only transmitted when the user typed a new value. An
    // empty field keeps the stored one, which is never sent back.
    if (form.password) payload.password = form.password;

    const { error: requestError } = await request('setJellyfinSettings', {
      settings: payload,
    });
    if (requestError) {
      setError(typeof requestError === 'string'
        ? requestError
        : requestError.message);
      setIsSaving(false);
      return;
    }
    await loadSettings();
    setIsSaving(false);
    setSuccess(true);
  };

  const renderSecretField = (key, label, configured) => (
    <TextField
      fullWidth
      label={label}
      onChange={handleChange(key)}
      placeholder={configured ? t('settings.jellyfin.secret-keep') : ''}
      size="small"
      slotProps={configured ? {
        input: {
          endAdornment: (
            <InputAdornment position="end">
              <Tooltip title={t('settings.jellyfin.secret-configured')}>
                <LockIcon
                  data-testid="jellyfin-secret-lock"
                  fontSize="small"
                />
              </Tooltip>
            </InputAdornment>
          ),
        },
      } : undefined}
      type="password"
      value={form[key] || ''}
    />
  );

  const renderAddressField = (field, labelKey, placeholder, testLabelKey) => {
    const connectionTest = connectionTests[field] || EMPTY_CONNECTION_TEST;
    return (
      <Grid>
        <Grid container spacing={1} sx={{ flexWrap: 'nowrap' }}>
          <Grid sx={{ flexGrow: 1 }}>
            <TextField
              fullWidth
              label={t(labelKey)}
              onChange={handleChange(field)}
              placeholder={placeholder}
              size="small"
              value={form[field] || ''}
            />
          </Grid>
          <Grid sx={{ alignSelf: 'center' }}>
            <Button
              disabled={
                connectionTest.testing || !String(form[field] || '').trim()
              }
              onClick={handleTestConnection(field)}
              startIcon={connectionTest.testing
                ? <CircularProgress size={16} />
                : <WifiTetheringIcon />}
              variant="outlined"
            >
              {t(testLabelKey)}
            </Button>
          </Grid>
        </Grid>
        {connectionTest.error &&
          <Alert severity="error" sx={{ marginTop: 1 }}>
            {connectionTest.error}
          </Alert>
        }
        {connectionTest.result?.found &&
          <Alert severity="success" sx={{ marginTop: 1 }}>
            <Box sx={{ display: 'flex', alignItems: 'center' }}>
              <Box sx={{ flexGrow: 1 }}>
                {t('settings.jellyfin.test-found', {
                  url: connectionTest.result.url,
                })}
              </Box>
              <Button
                onClick={handleAdoptFoundAddress(field)}
                size="small"
              >
                {t('settings.jellyfin.test-adopt')}
              </Button>
            </Box>
          </Alert>
        }
        {connectionTest.result && !connectionTest.result.found &&
          <Alert severity="warning" sx={{ marginTop: 1 }}>
            {t('settings.jellyfin.test-not-found')}
            {connectionTest.result.candidates?.length > 0 && (
              <Box sx={{ marginTop: 0.5 }}>
                {t('settings.jellyfin.test-candidates')}
                <Box component="ul" sx={{ margin: 0.5, paddingLeft: 2 }}>
                  {connectionTest.result.candidates.map((candidate) => (
                    <li key={candidate}>{candidate}</li>
                  ))}
                </Box>
              </Box>
            )}
          </Alert>
        }
      </Grid>
    );
  };

  if (isLoading && !settings) {
    return (
      <SettingsSection id="jellyfin" title={t('settings.jellyfin.title')}>
        <CircularProgress size={24} />
      </SettingsSection>
    );
  }

  return (
    <SettingsSection id="jellyfin" title={t('settings.jellyfin.title')}>
      <CardContent sx={{ padding: 0 }}>
        <Grid container spacing={2} sx={{ flexDirection: 'column' }}>
          <Grid>
            <FormControlLabel
              control={
                <Switch
                  checked={Boolean(form.enabled)}
                  onChange={handleChange('enabled')}
                />
              }
              label={t('settings.jellyfin.enabled')}
            />
          </Grid>
          {renderAddressField(
            'host',
            'settings.jellyfin.host',
            'http://192.168.1.10:8096',
            'settings.jellyfin.test',
          )}
          {renderAddressField(
            'fallback_host',
            'settings.jellyfin.fallback-host',
            'https://jellyfin.example.org',
            'settings.jellyfin.test-fallback',
          )}
          <Grid>
            <Alert severity="info">
              {t('settings.jellyfin.fallback-hint')}
            </Alert>
          </Grid>
          <Grid>
            <TextField
              fullWidth
              label={t('settings.jellyfin.username')}
              onChange={handleChange('username')}
              size="small"
              value={form.username || ''}
            />
          </Grid>
          <Grid>
            {renderSecretField(
              'password',
              t('settings.jellyfin.password'),
              Boolean(settings?.has_password),
            )}
          </Grid>
          <Grid>
            <TextField
              fullWidth
              label={t('settings.jellyfin.catalog-cache-ttl')}
              onChange={handleChange('catalog_cache_ttl')}
              size="small"
              type="number"
              value={form.catalog_cache_ttl ?? ''}
            />
          </Grid>
          <Grid>
            <TextField
              fullWidth
              label={t('settings.jellyfin.request-timeout')}
              onChange={handleChange('request_timeout')}
              size="small"
              type="number"
              value={form.request_timeout ?? ''}
            />
          </Grid>
          <Grid>
            <Alert severity="info">
              {t('settings.jellyfin.user-hint')}
            </Alert>
          </Grid>
          <Grid>
            <Alert severity="info">
              {t('settings.jellyfin.secret-warning')}
            </Alert>
          </Grid>
          <Grid>
            <Alert severity="info">
              {t('settings.jellyfin.restart-hint')}
            </Alert>
          </Grid>
          {error &&
            <Grid>
              <Alert severity="error">{error}</Alert>
            </Grid>
          }
          {success &&
            <Grid>
              <Alert severity="success">{t('settings.jellyfin.saved')}</Alert>
            </Grid>
          }
        </Grid>
      </CardContent>
      <CardActions sx={{ justifyContent: 'flex-end' }}>
        <Button
          disabled={isSaving}
          onClick={handleSave}
          startIcon={<SaveIcon />}
          variant="contained"
        >
          {t('settings.jellyfin.save')}
        </Button>
      </CardActions>
    </SettingsSection>
  );
};

export default SettingsJellyfin;
