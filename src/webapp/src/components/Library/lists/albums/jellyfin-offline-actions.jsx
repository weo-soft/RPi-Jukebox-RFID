import { memo } from 'react';
import { useTranslation } from 'react-i18next';

import {
  Box,
  Button,
  Chip,
  IconButton,
  Tooltip,
} from '@mui/material';

import CheckBoxIcon from '@mui/icons-material/CheckBox';
import CloseIcon from '@mui/icons-material/Close';
import DeleteIcon from '@mui/icons-material/Delete';
import DownloadIcon from '@mui/icons-material/Download';

import request from '../../../../utils/request';

const BADGE_COLORS = {
  complete: 'success',
  downloading: 'info',
  error: 'error',
  orphaned: 'error',
  partial: 'default',
  queued: 'info',
  stale: 'warning',
};

const actionButtonSx = {
  minHeight: 44,
  minWidth: 44,
};

const stopEvent = (event) => {
  event?.stopPropagation?.();
  event?.preventDefault?.();
};

export const JellyfinOfflineBadge = ({ state }) => {
  const { t } = useTranslation();
  if (!state || state === 'none') return null;
  return (
    <Chip
      color={BADGE_COLORS[state] || 'default'}
      data-testid="jellyfin-offline-badge"
      label={t(`library.jellyfin-offline.states.${state}`)}
      size="small"
    />
  );
};

export const JellyfinOfflineRowActions = ({
  canDownload,
  contentUri,
  onDownload,
  onRemove,
  state,
}) => {
  const { t } = useTranslation();
  const showDownload = canDownload !== false
    && !['complete', 'queued', 'downloading'].includes(state);
  const showRemove = Boolean(state) && state !== 'none';

  const download = async (event) => {
    stopEvent(event);
    if (onDownload) {
      await onDownload(contentUri);
      return;
    }
    await request('downloadJellyfinItems', { content_uris: [contentUri] });
  };

  const remove = async (event) => {
    stopEvent(event);
    if (onRemove) {
      await onRemove(contentUri);
      return;
    }
    await request('removeJellyfinItems', { content_uris: [contentUri] });
  };

  if (!showDownload && !showRemove) return null;
  return (
    <Box sx={{ display: 'flex', gap: 0.5 }} onClick={stopEvent}>
      {showDownload &&
        <Tooltip title={t('library.jellyfin-offline.actions.download')}>
          <IconButton
            aria-label={t('library.jellyfin-offline.actions.download')}
            onClick={download}
            size="small"
          >
            <DownloadIcon />
          </IconButton>
        </Tooltip>
      }
      {showRemove &&
        <Tooltip title={t('library.jellyfin-offline.actions.remove')}>
          <IconButton
            aria-label={t('library.jellyfin-offline.actions.remove')}
            color="error"
            onClick={remove}
            size="small"
          >
            <DeleteIcon />
          </IconButton>
        </Tooltip>
      }
    </Box>
  );
};

const JellyfinOfflineLibraryActions = ({
  canDownload,
  isSelecting,
  onCancelSelection,
  onDownloadSelected,
  onRemoveSelected,
  onStartSelection,
  selectedCount,
}) => {
  const { t } = useTranslation();

  return (
    <Box
      aria-label={t('library.jellyfin-offline.actions-label')}
      role="toolbar"
      sx={{
        display: 'flex',
        flexWrap: 'wrap',
        gap: 1,
        justifyContent: { xs: 'stretch', sm: 'flex-start' },
        marginBottom: 1,
        width: '100%',
        '& > button': {
          flex: { xs: '1 1 auto', sm: '0 0 auto' },
        },
      }}
    >
      {isSelecting
        ? <>
            <Button
              disabled={selectedCount === 0 || canDownload === false}
              onClick={onDownloadSelected}
              startIcon={<DownloadIcon />}
              sx={actionButtonSx}
              variant="contained"
            >
              {t('library.jellyfin-offline.actions.download-selected', {
                count: selectedCount,
              })}
            </Button>
            <Button
              color="error"
              disabled={selectedCount === 0}
              onClick={onRemoveSelected}
              startIcon={<DeleteIcon />}
              sx={actionButtonSx}
              variant="outlined"
            >
              {t('library.jellyfin-offline.actions.remove-selected', {
                count: selectedCount,
              })}
            </Button>
            <Button
              onClick={onCancelSelection}
              startIcon={<CloseIcon />}
              sx={actionButtonSx}
              variant="outlined"
            >
              {t('general.buttons.cancel')}
            </Button>
          </>
        : <Button
            onClick={onStartSelection}
            startIcon={<CheckBoxIcon />}
            sx={actionButtonSx}
            variant="outlined"
          >
            {t('library.jellyfin-offline.actions.select')}
          </Button>
      }
    </Box>
  );
};

export default memo(JellyfinOfflineLibraryActions);
