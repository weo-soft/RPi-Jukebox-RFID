import { memo, useContext, useEffect, useState } from 'react';
import { useParams, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import {
  Grid,
  List,
  Typography,
} from '@mui/material';

import { Loading } from '../../../../general';

import request from '../../../../../utils/request';
import PubSubContext from '../../../../../context/pubsub/context';

import SongListHeader from './song-list-header';
import SongListHeadline from './song-list-headline';
import SongListControls from './song-list-controls';
import SongListItem from './song-list-item';

import { LIBRARY_LIST_SX } from '../../list-layout';
import useOfflineStatusVersion from '../../../../../hooks/useOfflineStatusVersion';

const SongListView = memo(function SongListView({
  isSelecting,
  offlineVersion,
  provider: providerProperty,
  registerMusicToCard,
  view: viewProperty,
}) {
  const { t } = useTranslation();
  const { artist, album, provider: routeProvider, view: routeView } = useParams();
  const [searchParams] = useSearchParams();
  const provider = providerProperty || routeProvider || 'mpd';
  const view = viewProperty || routeView || 'albums';
  const contentUri = searchParams.get('content_uri') || undefined;
  const [songs, setSongs] = useState([]);
  const [error, setError] = useState(null);
  const [isLoading, setIsLoading] = useState(true);

  useEffect(() => {
    const getSongList = async () => {
      setIsLoading(true);
      const { result, error } = await request(
        'songList',
        {
          album: decodeURIComponent(album),
          albumartist: decodeURIComponent(artist),
          content_uri: contentUri,
          provider,
        }
      );
      setIsLoading(false);

      if(result) {
        setSongs(result);
      }
      if(error) setError(error);
    }

    getSongList();
  }, [album, artist, contentUri, offlineVersion, provider]);

  return (
    <Grid container id="song-list" size={12}>
      <SongListHeader provider={provider} view={view} />
      <SongListHeadline
        album={decodeURIComponent(album)}
        artist={decodeURIComponent(artist)}
      />
      <SongListControls
        album={decodeURIComponent(album)}
        albumartist={decodeURIComponent(artist)}
        contentUri={contentUri}
        disabled={songs.length === 0}
        isSelecting={isSelecting}
        provider={provider}
        registerMusicToCard={registerMusicToCard}
      />
      <Grid
        container
        size={12}
        spacing={1}
        sx={{
          display: 'flex',
          justifyContent: 'center',
          marginTop: '0'
        }}
      >
        {isLoading
          ? <Loading />
          : <List sx={LIBRARY_LIST_SX}>
              {songs.map(song =>
                <SongListItem
                  key={song.file || song.track}
                  song={song}
                  isSelecting={isSelecting}
                  registerMusicToCard={registerMusicToCard}
                />
              )}
            </List>
        }
        {error &&
          <Typography>{`${t('library.albums.no-songs-in-album')} 🤔`}</Typography>
        }
      </Grid>
    </Grid>
  );
});

const SongList = (props) => {
  const { state: published } = useContext(PubSubContext);
  const offlineVersion = useOfflineStatusVersion(
    published?.['jellyfin.offline']);
  return <SongListView {...props} offlineVersion={offlineVersion} />;
};

export default SongList;
