import { forwardRef, memo, useContext } from 'react';
import {
  Link,
  useLocation,
} from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import {
  Avatar,
  Checkbox,
  ListItem,
  ListItemAvatar,
  ListItemButton,
  ListItemIcon,
  ListItemText,
  Typography,
} from '@mui/material';

import noCover from '../../../../../assets/noCover.jpg';

import {
  LIBRARY_AVATAR_SX,
  LIBRARY_PRIMARY_SX,
  LIBRARY_ROW_SX,
  LIBRARY_SECONDARY_SX,
} from '../../list-layout';

import AppSettingsContext from '../../../../../context/appsettings/context';
import useCoverArt from '../../../../../hooks/useCoverArt';
import {
  JellyfinOfflineBadge,
  JellyfinOfflineRowActions,
} from '../jellyfin-offline-actions';

/*
 * One album as a row: a link into the album or one entry of a multiple choice.
 * The caller decides between them with 'onToggle' and 'isManagementSelecting';
 * 'note' carries what the row has to say about the album besides its name.
 */
const AlbumListItem = ({
  albumartist,
  album,
  can_download,
  content_type,
  content_uri,
  cover_url,
  isButton = true,
  isManagementSelecting = false,
  isSelected = false,
  note = null,
  offline_state,
  onDownload,
  onRemove,
  onToggle,
  onToggleSelected,
  provider = 'mpd',
  view = 'albums',
}) => {
  const { t } = useTranslation();
  const { search: urlSearch } = useLocation();

  const {
    settings,
  } = useContext(AppSettingsContext);

  const {
    show_covers,
  } = settings;

  const { cover } = useCoverArt({
    command: 'getAlbumCover',
    args: { albumartist, album, content_uri, provider },
    enabled: show_covers && Boolean(albumartist && album),
    initialUrl: cover_url,
  });
  const coverImage = cover || noCover;

  const AlbumLink = forwardRef((props, ref) => {
    const artist = encodeURIComponent(albumartist || t('library.albums.unknown-artist'));
    const encodedAlbum = encodeURIComponent(album || t('library.albums.unknown-album'));

    const searchParams = new URLSearchParams(urlSearch);
    if (content_uri) searchParams.set('content_uri', content_uri);
    else searchParams.delete('content_uri');
    const search = searchParams.toString();
    const location = [
      `/library/${provider}/${view}/${artist}/${encodedAlbum}`,
      search ? `?${search}` : '',
    ].join('');

    return <Link ref={ref} to={location} {...props} />
  });
  AlbumLink.displayName = 'AlbumLink';

  const content = (
    <>
      {onToggle &&
        <ListItemIcon sx={{ minWidth: 44 }}>
          <Checkbox
            checked={isSelected}
            edge="start"
            readOnly
            slotProps={{
              input: {
                'aria-label': t('library.albums.select-item', {
                  album: album || t('library.albums.unknown-album'),
                }),
              },
            }}
            tabIndex={-1}
          />
        </ListItemIcon>
      }
      {show_covers &&
        <ListItemAvatar sx={{ minWidth: 104 }}>
          <Avatar
            alt="Cover"
            src={coverImage}
            sx={LIBRARY_AVATAR_SX}
            variant="rounded"
          />
        </ListItemAvatar>
      }
      <ListItemText
        primary={album || t('library.albums.unknown-album')}
        secondary={[
          albumartist,
          provider === 'spotify'
            ? t(`library.albums.spotify-${content_type || 'album'}`)
            : null,
        ].filter(Boolean).join(' · ') || null}
        slotProps={{
          primary: { sx: LIBRARY_PRIMARY_SX },
          secondary: { sx: LIBRARY_SECONDARY_SX },
        }}
      />
      {note &&
        <Typography color="textSecondary" variant="contentBody" sx={{ whiteSpace: 'nowrap' }}>
          {note}
        </Typography>
      }
      {provider === 'jellyfin' &&
        <JellyfinOfflineBadge state={offline_state} />
      }
      {provider === 'jellyfin' &&
        <JellyfinOfflineRowActions
          canDownload={can_download}
          contentUri={content_uri}
          onDownload={onDownload}
          onRemove={onRemove}
          state={offline_state}
        />
      }
    </>
  );

  return (
    <ListItem
      disablePadding={isButton || isManagementSelecting}
      key={content_uri || album}
    >
      {isManagementSelecting
        ? (
          <ListItemButton
            onClick={() => onToggleSelected({
              album,
              albumartist,
              can_download,
              content_type,
              content_uri,
              cover_url,
              offline_state,
              provider,
            })}
            selected={isSelected}
            sx={{ minHeight: 56 }}
          >
            <ListItemIcon sx={{ minWidth: 44 }}>
              <Checkbox
                checked={isSelected}
                edge="start"
                slotProps={{
                  input: {
                    'aria-label': t('library.spotify.manager.select-item', {
                      name: album,
                    }),
                  },
                }}
                tabIndex={-1}
              />
            </ListItemIcon>
            {content}
          </ListItemButton>
        )
        : isButton && onToggle
        ? (
          <ListItemButton onClick={onToggle} selected={isSelected} sx={LIBRARY_ROW_SX}>
            {content}
          </ListItemButton>
        )
        : isButton
        ? (
          <ListItemButton component={AlbumLink} nativeButton={false} sx={LIBRARY_ROW_SX}>
            {content}
          </ListItemButton>
        )
        : content
      }
    </ListItem>
  );
}

export default memo(AlbumListItem);
