const usbStorageStatus = {
  service_available: true,
  mounts: [
    {
      uuid: 'ABCD-1234',
      label: 'MUSIC',
      device: '/dev/sdb1',
      fs_type: 'vfat',
      read_only: false,
      size_bytes: 32000000000,
      free_bytes: 31000000000,
      state: 'mounted',
    },
  ],
  errors: [],
  mount_root: '/home/phoniebox/RPi-Jukebox-RFID/shared/audiofolders/usb',
  poll_interval_seconds: 2,
  debounce_seconds: 2,
  configuration_mismatch: false,
};

const testCover = {
  state: 'ready',
  url: '/cover-cache/test-cover.png',
  retry_after: null,
};

const jellyfinOfflineStatus = {
  can_download: true,
  identity_ok: true,
  auto_sync_cards: false,
  used_bytes: 123456,
  free_bytes: 1000000000,
  min_free_bytes: 200 * 1024 * 1024,
  track_states: {
    complete: 2,
    stale: 1,
    queued: 0,
    downloading: 0,
    error: 0,
    orphaned: 0,
  },
  requests: [
    {
      id: 1,
      kind: 'items',
      priority: 100,
      state: 'complete',
      total_items: 2,
      done_items: 2,
      total_bytes: 123456,
      error: null,
    },
  ],
  storage_target: 'internal',
  storage_available: true,
  storage_error: null,
  storage_path: '/home/phoniebox/shared/media/jellyfin',
};

const jellyfinStorageTargets = {
  target: 'internal',
  storage_available: true,
  storage_error: null,
  used_bytes: jellyfinOfflineStatus.used_bytes,
  free_bytes: jellyfinOfflineStatus.free_bytes,
  min_free_bytes: jellyfinOfflineStatus.min_free_bytes,
  targets: [
    {
      target: 'internal',
      available: true,
      free_bytes: jellyfinOfflineStatus.free_bytes,
    },
  ],
};

const jellyfinOfflineResults = {
  get_status: jellyfinOfflineStatus,
  get_storage_targets: jellyfinStorageTargets,
  download_items: { ...jellyfinOfflineStatus, ok: true, request_id: 2 },
  prepare_cards: { ...jellyfinOfflineStatus, ok: true, request_id: 2 },
  prepare_library: { ...jellyfinOfflineStatus, ok: true, request_id: 2 },
  confirm_download: { ...jellyfinOfflineStatus, ok: true, request_id: 2 },
  cancel_download: { ...jellyfinOfflineStatus, ok: true, request_id: 2 },
  remove_items: { ...jellyfinOfflineStatus, ok: true },
  clear_all: {
    ...jellyfinOfflineStatus,
    ok: true,
    used_bytes: 0,
    requests: [],
  },
  set_auto_sync_cards: { ...jellyfinOfflineStatus, ok: true },
  verify_offline: { ...jellyfinOfflineStatus, ok: true, request_id: 3 },
  change_storage_target: { ...jellyfinOfflineStatus, ok: true },
};

export const rpcResults = {
  get_app_settings: { show_covers: false },
  get_button_settings: {
    state: 'running',
    enabled: true,
    bus: 1,
    address: '0x20',
    config_file: 'shared/settings/mcp23017.yaml',
    last_error: null,
    actions: [
      { id: 'play_pause', label: 'Play/Pause', type: 'momentary' },
      { id: 'next', label: 'Next title', type: 'momentary' },
    ],
    pins: Array.from({ length: 16 }, (_, pin) => ({
      pin,
      name: pin < 8 ? `GPA${pin}` : `GPB${pin - 8}`,
      assigned: false,
      button: null,
      action_id: null,
      type: null,
      advanced: false,
      valid: true,
      error: null,
    })),
  },
  get_autohotspot_status: 'inactive',
  get_disk_usage: { used: 8_000, total: 32_000 },
  get_folder_content: [
    {
      name: 'Albums',
      relpath: 'Music/Rock/Albums',
      type: 'directory',
    },
    {
      name: 'sample.mp3',
      relpath: 'Music/Rock/sample.mp3',
      type: 'file',
    },
  ],
  get_ip_address: '192.168.1.42',
  get_outputs: {
    active_sink: 'speaker',
    sink_list: [
      { alias: 'Built-in speaker', pulse_sink_name: 'speaker' },
      { alias: 'USB audio', pulse_sink_name: 'usb' },
    ],
  },
  get_soft_max_volume: 80,
  get_state: {
    enabled: false,
    remaining_seconds: 0,
    running: false,
  },
  get_volume: 42,
  get_status: usbStorageStatus,
  get_album_cover: testCover,
  get_track_cover: testCover,
  list_albums: [
    { albumartist: 'Daft Punk', album: ['Discovery', 'Random Access Memories'] },
    { albumartist: 'Massive Attack', album: 'Mezzanine' },
  ],
  list_songs_by_artist_and_album: [
    {
      album: 'Bedtime Stories',
      artist: 'Storyteller',
      duration: 180,
      file: 'service:track:chapter-one',
      provider: 'streaming',
      title: 'Chapter One',
      track: '1',
    },
  ],
  list_cards: {
    '0001234567': {
      action: { args: [] },
      from_alias: '',
      func: 'play',
    },
  },
  unmount: { ok: true },
};

export const socketEvents = {
  'batt_status': {
    available: true,
    charging: false,
    current_ma: -450,
    power_w: 5.4,
    soc: 76,
    state: 'discharging',
    voltage: 12005,
    voltage_v: 12.005,
  },
  'core.plugins.loaded': { battmon: true },
  'core.version': '3.7.0-alpha',
  'host.temperature.cpu': '47.2',
  'host.timer.cputemp': { enabled: true },
  'playerstatus': {
    album: 'Discovery',
    artist: 'Daft Punk',
    duration: '224',
    elapsed: '42',
    file: 'Daft Punk/Discovery/One More Time.mp3',
    random: '0',
    repeat: '0',
    single: '0',
    songid: '1',
    state: 'play',
    title: 'One More Time',
  },
  'volume.level': { mute: false, volume: 42 },
  'jellyfin.offline': jellyfinOfflineStatus,
  'usb.storage': usbStorageStatus,
};

export async function mockBackend(
  page,
  {
    albums,
    cards,
    cachedCardId,
    coverGate,
    failRpc = false,
    libraryPageSize = 100,
    navigationVisibleGlobal = false,
    navigationVisibleKioskSeed = false,
    providerAlbums,
    rpcGate,
    showCovers = false,
    streamingLibrary = false,
    spotifyConnected = true,
    spotifyLibrary = false,
    timerEvents = {},
  } = {},
) {
  const eventSockets = new Set();
  const libraryCalls = [];
  const rpcCalls = [];
  let spotifyLibraryState = { mode: 'account', items: [] };
  let usbStorageMounted = true;
  const subscribedTopics = new Set();
  // The card database of the mock follows registrations and deletions, and the
  // event cache keeps the last value of every published topic - the broker of
  // the core repeats it on every subscription.
  const cardEntries = { ...(cards ?? rpcResults.list_cards) };
  const lastEvents = {};
  if (cachedCardId !== undefined) lastEvents['rfid.card_id'] = cachedCardId;

  await page.addInitScript(() => {
    window.localStorage.setItem('i18nextLng', 'en');
  });

  await page.route('**/api/v1/library/entries**', async route => {
    const requestUrl = new URL(route.request().url());
    libraryCalls.push(requestUrl.searchParams.get('folder'));
    await route.fulfill({
      body: JSON.stringify({
        entries: rpcResults.get_folder_content,
      }),
      contentType: 'application/json',
      status: 200,
    });
  });

  await page.route('**/api/v1/spotify', route => route.fulfill({
    body: JSON.stringify({
      configured: true,
      connected: spotifyConnected,
      device_name: 'Phoniebox',
      enabled: true,
      redirect_uri: 'https://box.example/api/v1/spotify/oauth/callback',
    }),
    contentType: 'application/json',
    status: 200,
  }));

  await page.route('**/api/v1/spotify/oauth/start', route => {
    const origin = new URL(route.request().url()).origin;
    return route.fulfill({
      body: JSON.stringify({
        authorization_url: `${origin}/logo192.png#spotify-authorize`,
      }),
      contentType: 'application/json',
      status: 200,
    });
  });

  await page.route('**/api/v1/spotify/library', async route => {
    const request = route.request();
    if (request.method() === 'PUT') {
      spotifyLibraryState = {
        ...spotifyLibraryState,
        mode: request.postDataJSON().mode,
      };
    }
    await route.fulfill({
      body: JSON.stringify(spotifyLibraryState),
      contentType: 'application/json',
      status: 200,
    });
  });

  await page.route('**/api/v1/spotify/library/items', async route => {
    const request = route.request();
    if (request.method() === 'POST') {
      const item = {
        album: 'Quiet Time',
        albumartist: 'Family',
        content_type: 'playlist',
        content_uri: 'spotify:playlist:quiet-time',
        cover_url: null,
        provider: 'spotify',
      };
      spotifyLibraryState = {
        ...spotifyLibraryState,
        items: [...spotifyLibraryState.items, item],
      };
      await route.fulfill({
        body: JSON.stringify({ item }),
        contentType: 'application/json',
        status: 201,
      });
      return;
    }
    const { uri, uris } = request.postDataJSON();
    const removedUris = new Set(uris || [uri]);
    spotifyLibraryState = {
      ...spotifyLibraryState,
      items: spotifyLibraryState.items.filter(
        item => !removedUris.has(item.content_uri),
      ),
    };
    await route.fulfill({
      body: JSON.stringify(spotifyLibraryState),
      contentType: 'application/json',
      status: 200,
    });
  });

  await page.route('**/api/v1/rpc', async route => {
    const request = route.request();
    const payload = request.postDataJSON();
    rpcCalls.push(payload);

    if (rpcGate) {
      await rpcGate;
    }

    if (coverGate && ['get_album_cover', 'get_track_cover'].includes(payload.method)) {
      await coverGate;
    }

    if (failRpc) {
      await route.fulfill({
        body: JSON.stringify({ error: 'Backend unavailable' }),
        contentType: 'application/json',
        status: 503,
      });
      return;
    }

    const key = payload.method || payload.plugin;
    let result = rpcResults[key] ?? null;
    if (payload.plugin === 'jellyfin_offline') {
      result = jellyfinOfflineResults[key] ?? jellyfinOfflineStatus;
      if (key === 'set_auto_sync_cards') {
        result = {
          ...jellyfinOfflineStatus,
          auto_sync_cards: Boolean(payload.kwargs?.enabled),
          ok: true,
        };
      }
    }
    if (key === 'get_status' && payload.plugin !== 'jellyfin_offline') {
      result = {
        ...usbStorageStatus,
        mounts: usbStorageMounted ? usbStorageStatus.mounts : [],
      };
    }
    if (key === 'unmount') {
      usbStorageMounted = false;
      result = { ok: true };
    }
    if (key === 'list_cards') {
      result = cardEntries;
    }
    if (key === 'register_card') {
      // The shape of the decoded entry, as list_cards delivers it.
      cardEntries[payload.kwargs.card_id] = {
        from_alias: payload.kwargs.cmd_alias,
        action: { args: payload.kwargs.args },
        ...(payload.kwargs.ignore_same_id_delay !== undefined && {
          ignore_same_id_delay: payload.kwargs.ignore_same_id_delay,
        }),
      };
      result = null;
    }
    if (key === 'delete_card') {
      delete cardEntries[payload.kwargs.card_id];
      result = null;
    }
    if (key === 'get_app_settings') {
      result = {
        library_page_size: libraryPageSize,
        navigation_visible_global: navigationVisibleGlobal,
        navigation_visible_kiosk_seed: navigationVisibleKioskSeed,
        show_covers: showCovers,
      };
    }
    if (
      key === 'list_songs_by_artist_and_album' &&
      payload.kwargs.provider === 'spotify'
    ) {
      result = rpcResults.list_songs_by_artist_and_album.map(song => ({
        ...song,
        file: 'spotify:track:chapter-one',
        provider: 'spotify',
      }));
    }
    if (key === 'list_library_sources') {
      result = [
        {
          id: 'mpd',
          label: 'Local',
          views: [
            {
              id: 'albums',
              label: 'Albums',
              kind: 'items',
              content_types: ['album'],
            },
            {
              id: 'folders',
              label: 'Folders',
              kind: 'folders',
              content_types: [],
            },
          ],
        },
        ...(streamingLibrary ? [{
          id: 'streaming',
          label: 'Streaming',
          views: [
            {
              id: 'playlists',
              label: 'Playlists',
              kind: 'items',
              content_types: ['playlist'],
            },
          ],
        }] : []),
        {
          id: 'spotify',
          label: 'Spotify',
          views: [
            {
              id: 'albums',
              label: 'Albums',
              kind: 'items',
              content_types: ['album'],
            },
            {
              id: 'playlists',
              label: 'Playlists',
              kind: 'items',
              content_types: ['playlist'],
            },
            {
              id: 'tracks',
              label: 'Tracks',
              kind: 'items',
              content_types: ['track', 'collection'],
            },
          ],
        },
      ];
    }
    if (key === 'list_library_items') {
      const localItems = (albums ?? rpcResults.list_albums).flatMap(entry => (
        (Array.isArray(entry.album) ? entry.album : [entry.album]).map(album => ({
          ...entry,
          album,
          content_type: 'album',
          provider: 'mpd',
        }))
      ));
      // Albums of a provider source arrive flat, each with its provider and the
      // stable content URI of the album.
      const providerAlbumItems = (providerAlbums ?? []).map(entry => ({
        ...entry,
        content_type: 'album',
      }));
      const streamingItems = streamingLibrary ? [{
        albumartist: 'Family',
        album: 'Bedtime Stories',
        content_type: 'playlist',
        content_uri: 'service:playlist:bedtime',
        provider: 'streaming',
      }] : [];
      const spotifyItems = spotifyLibraryState.mode === 'curated'
        ? spotifyLibraryState.items
        : (spotifyLibrary ? [{
          albumartist: 'Family',
          album: 'Bedtime Stories',
          content_type: 'playlist',
          content_uri: 'spotify:playlist:bedtime',
          provider: 'spotify',
        }] : []);
      result = [
        ...localItems,
        ...providerAlbumItems,
        ...streamingItems,
        ...spotifyItems,
      ].filter(item => (
        (!payload.kwargs.provider || item.provider === payload.kwargs.provider) &&
        (
          !payload.kwargs.content_types ||
          payload.kwargs.content_types.includes(item.content_type)
        )
      ));
    }
    await route.fulfill({
      body: JSON.stringify({
        id: payload.id,
        result,
      }),
      contentType: 'application/json',
      status: 200,
    });
  });

  await page.route('**/cover-cache/test-cover.png', route => route.fulfill({
    contentType: 'image/png',
    path: 'public/logo192.png',
    status: 200,
  }));

  await page.routeWebSocket('**/api/v1/events', socket => {
    eventSockets.add(socket);
    socket.onMessage(message => {
      const payload = JSON.parse(message);
      if (payload.type !== 'subscribe') {
        return;
      }

      payload.topics.forEach(topic => {
        subscribedTopics.add(topic);
        const events = { ...socketEvents, ...timerEvents, ...lastEvents };
        if (topic in events) {
          socket.send(JSON.stringify({
            type: 'event',
            topic,
            data: events[topic],
          }));
        }
      });
    });
  });

  const publishEvent = (topic, data) => {
    lastEvents[topic] = data;
    eventSockets.forEach(socket => {
      socket.send(JSON.stringify({
        type: 'event',
        topic,
        data,
      }));
    });
  };

  return {
    libraryCalls,
    publishEvent,
    rpcCalls,
    subscribedTopics,
  };
}
