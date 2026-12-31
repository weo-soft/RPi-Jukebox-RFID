import {
  memo,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import {
  useLocation,
  useNavigate,
} from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import {
  Alert,
  Box,
  Typography,
} from "@mui/material";

import { Loading } from '../../../general';
import AppSettingsContext from '../../../../context/appsettings/context';
import request from '../../../../utils/request';
import {
  addSpotifyLibraryItem,
  getSpotifyLibrary,
  removeSpotifyLibraryItems,
} from '../../../../utils/spotify-api';
import { flatByAlbum } from '../../../../utils/utils';
import PubSubContext from '../../../../context/pubsub/context';

import AlbumList from "./album-list";
import AddSpotifyItemDialog from '../spotify/add-item-dialog';
import DeleteSpotifyItemsDialog from '../spotify/delete-items-dialog';
import LibraryPagination from '../pagination';
import SpotifyLibraryActions from '../spotify/library-actions';
import JellyfinOfflineLibraryActions from './jellyfin-offline-actions';
import {
  readLibraryPageSize,
  resolveLibraryPageSize,
  writeLibraryPageSize,
} from '../page-size';
import useOfflineStatusVersion from '../../../../hooks/useOfflineStatusVersion';

const SPOTIFY_VIEWS = {
  album: 'albums',
  playlist: 'playlists',
  track: 'tracks',
};

const AlbumsView = memo(function AlbumsView({
  contentTypes,
  isSelecting = false,
  musicFilter,
  offlineVersion,
  provider,
  view,
}) {
  const { t } = useTranslation();
  const { search: urlSearch } = useLocation();
  const navigate = useNavigate();
  const { settings } = useContext(AppSettingsContext);

  const [albums, setAlbums] = useState([]);
  const [actionError, setActionError] = useState(null);
  const [addDialogOpen, setAddDialogOpen] = useState(false);
  const [catalogError, setCatalogError] = useState(null);
  const [deleteItems, setDeleteItems] = useState([]);
  const [isManagementSelecting, setIsManagementSelecting] = useState(false);
  const [isLoading, setIsLoading] = useState(true);
  const [library, setLibrary] = useState(null);
  const [libraryError, setLibraryError] = useState(null);
  const [localPageSize, setLocalPageSize] = useState(() => readLibraryPageSize());
  const [page, setPage] = useState(1);
  const [reloadNumber, setReloadNumber] = useState(0);
  const [selectedUris, setSelectedUris] = useState(new Set());

  const pageSize = resolveLibraryPageSize(localPageSize, settings?.library_page_size);
  const contentTypesKey = contentTypes?.join(',') || '';

  useEffect(() => {
    let isCurrent = true;
    const fetchAlbumList = async () => {
      setIsLoading(true);
      setCatalogError(null);
      const { result, error } = await request('libraryItems', {
        provider,
        content_types: contentTypesKey ? contentTypesKey.split(',') : undefined,
      });
      if (!isCurrent) return;
      setIsLoading(false);

      if(result) setAlbums(result.reduce(flatByAlbum, []));
      if(error) setCatalogError(error);
    }

    fetchAlbumList();
    return () => {
      isCurrent = false;
    };
  }, [contentTypesKey, offlineVersion, provider, reloadNumber]);

  useEffect(() => {
    let isCurrent = true;
    if (provider !== 'spotify') {
      setLibrary(null);
      return undefined;
    }
    const fetchLibrary = async () => {
      try {
        const nextLibrary = await getSpotifyLibrary();
        if (isCurrent) {
          setLibrary(nextLibrary);
          setLibraryError(null);
        }
      }
      catch (requestError) {
        if (isCurrent) setLibraryError(requestError);
      }
    };
    fetchLibrary();
    return () => {
      isCurrent = false;
    };
  }, [provider, reloadNumber]);

  useEffect(() => {
    setIsManagementSelecting(false);
    setSelectedUris(new Set());
  }, [contentTypesKey, provider]);

  const filteredAlbums = useMemo(() => {
    if (musicFilter === '') return albums;

    const query = musicFilter.toLowerCase();
    return albums.filter(({ albumartist, album }) => (
      (albumartist || '').toLowerCase().includes(query)
      || (album || '').toLowerCase().includes(query)
    ));
  }, [albums, musicFilter]);

  const pageCount = Math.max(1, Math.ceil(filteredAlbums.length / pageSize));
  const currentPage = Math.min(page, pageCount);
  const visibleAlbums = useMemo(() => (
    filteredAlbums.slice((currentPage - 1) * pageSize, currentPage * pageSize)
  ), [currentPage, filteredAlbums, pageSize]);

  useEffect(() => {
    setPage(1);
  }, [musicFilter, pageSize, provider, view]);

  useEffect(() => {
    if (page > pageCount) setPage(pageCount);
  }, [page, pageCount]);

  const changePageSize = useCallback((size) => {
    writeLibraryPageSize(size);
    setLocalPageSize(size);
    setPage(1);
  }, []);

  const reload = useCallback(() => setReloadNumber((value) => value + 1), []);

  const addItem = useCallback(async (link) => {
    const { item } = await addSpotifyLibraryItem(link);
    setAddDialogOpen(false);
    const targetView = SPOTIFY_VIEWS[item.content_type] || 'albums';
    if (targetView === view) {
      reload();
    }
    else {
      navigate(`/library/${provider}/${targetView}${urlSearch}`);
    }
  }, [navigate, provider, reload, urlSearch, view]);

  const cancelSelection = useCallback(() => {
    setIsManagementSelecting(false);
    setSelectedUris(new Set());
  }, []);

  const toggleSelected = useCallback((item) => {
    setSelectedUris((uris) => {
      const nextUris = new Set(uris);
      if (nextUris.has(item.content_uri)) {
        nextUris.delete(item.content_uri);
      }
      else {
        nextUris.add(item.content_uri);
      }
      return nextUris;
    });
  }, []);

  const selectedItems = useMemo(() => albums.filter(
    ({ content_uri: contentUri }) => selectedUris.has(contentUri),
  ), [albums, selectedUris]);

  const removeItems = useCallback(async (items) => {
    await removeSpotifyLibraryItems(items.map(({ content_uri }) => content_uri));
    setDeleteItems([]);
    cancelSelection();
    reload();
  }, [cancelSelection, reload]);

  const runOfflineAction = useCallback(async (command, payload) => {
    setActionError(null);
    const { error: requestError } = await request(command, payload);
    if (requestError) {
      setActionError(typeof requestError === 'string'
        ? requestError
        : requestError.message);
      return;
    }
    reload();
  }, [reload]);

  const downloadItem = useCallback((contentUri) => runOfflineAction(
    'downloadJellyfinItems', { content_uris: [contentUri] }),
  [runOfflineAction]);
  const removeItem = useCallback((contentUri) => runOfflineAction(
    'removeJellyfinItems', { content_uris: [contentUri] }),
  [runOfflineAction]);
  const downloadSelected = useCallback(() => runOfflineAction(
    'downloadJellyfinItems', {
      content_uris: selectedItems.map(({ content_uri: uri }) => uri),
    }), [runOfflineAction, selectedItems]);
  const removeSelected = useCallback(() => runOfflineAction(
    'removeJellyfinItems', {
      content_uris: selectedItems.map(({ content_uri: uri }) => uri),
    }), [runOfflineAction, selectedItems]);

  const startSelection = useCallback(
    () => setIsManagementSelecting(true), []);
  const openAddDialog = useCallback(() => setAddDialogOpen(true), []);
  const closeAddDialog = useCallback(() => setAddDialogOpen(false), []);
  const selectForDeletion = useCallback(
    () => setDeleteItems(selectedItems), [selectedItems]);
  const closeDeleteDialog = useCallback(() => setDeleteItems([]), []);
  const clearActionError = useCallback(() => setActionError(null), []);

  const showManagement = (
    provider === 'spotify' &&
    library?.mode === 'curated' &&
    !isSelecting
  );
  const showJellyfinManagement = provider === 'jellyfin' && !isSelecting;
  const jellyfinCanDownload = albums.length > 0
    ? albums[0].can_download
    : null;

  return (
    <Box sx={{ width: '100%' }}>
      {showManagement &&
        <SpotifyLibraryActions
          isSelecting={isManagementSelecting}
          onAdd={openAddDialog}
          onCancelSelection={cancelSelection}
          onDeleteSelected={selectForDeletion}
          onStartSelection={startSelection}
          selectedCount={selectedUris.size}
        />
      }
      {showJellyfinManagement &&
        <JellyfinOfflineLibraryActions
          canDownload={jellyfinCanDownload}
          isSelecting={isManagementSelecting}
          onCancelSelection={cancelSelection}
          onDownloadSelected={downloadSelected}
          onRemoveSelected={removeSelected}
          onStartSelection={startSelection}
          selectedCount={selectedUris.size}
        />
      }
      {actionError &&
        <Alert onClose={clearActionError} severity="error" sx={{ marginBottom: 1 }}>
          {actionError}
        </Alert>
      }
      {libraryError &&
        <Alert severity="error" sx={{ marginBottom: 1 }}>
          {libraryError.message}
        </Alert>
      }
      {isLoading
        ? <Loading />
        : <>
            {filteredAlbums.length > 0 &&
              <LibraryPagination
                onPageChange={setPage}
                onPageSizeChange={changePageSize}
                page={currentPage}
                pageCount={pageCount}
                pageSize={pageSize}
              />
            }
            <AlbumList
              albums={visibleAlbums}
              isManagementSelecting={isManagementSelecting}
              musicFilter={musicFilter}
              onDownloadItem={provider === 'jellyfin' ? downloadItem : undefined}
              onRemoveItem={provider === 'jellyfin' ? removeItem : undefined}
              onToggleSelected={toggleSelected}
              selectedUris={selectedUris}
              view={view}
            />
          </>}
      {catalogError &&
        <Typography>{t('library.loading-error')}</Typography>
      }
      <AddSpotifyItemDialog
        onAdd={addItem}
        onClose={closeAddDialog}
        open={addDialogOpen}
      />
      <DeleteSpotifyItemsDialog
        items={deleteItems}
        onClose={closeDeleteDialog}
        onDelete={removeItems}
        open={deleteItems.length > 0}
      />
    </Box>
  );
});

const Albums = (props) => {
  const { state: published } = useContext(PubSubContext);
  const offlineVersion = useOfflineStatusVersion(
    published?.['jellyfin.offline']);
  return <AlbumsView {...props} offlineVersion={offlineVersion} />;
};

export default Albums;
