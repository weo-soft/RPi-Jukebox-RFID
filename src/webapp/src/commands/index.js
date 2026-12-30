const commands = {
  getTrackCover: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'get_track_cover',
  },
  getAlbumCover: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'get_album_cover',
  },
  directoryTreeOfAudiofolder: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'list_all_dirs',
  },
  albumList: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'list_albums',
  },
  librarySources: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'list_library_sources',
  },
  libraryItems: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'list_library_items',
  },
  songList: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'list_songs_by_artist_and_album',
  },
  getSongByUrl: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'get_song_by_url',
    argKeys: ['song_url', 'provider']
  },
  folderList: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'get_folder_content',
  },
  cardsList: {
    _package: 'cards',
    plugin: 'list_cards',
  },
  registerCard: {
    _package: 'cards',
    plugin: 'register_card',
  },
  deleteCard: {
    _package: 'cards',
    plugin: 'delete_card',
  },
  playerstatus: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'playerstatus'
  },

  // Player Actions
  play: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'play',
  },
  play_single: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'play_single',
    argKeys: ['song_url', 'provider']
  },
  play_folder: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'play_folder',
    argKeys: ['folder', 'recursive'],
    argDefaults: { recursive: false },
  },
  play_album: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'play_album',
    argKeys: ['albumartist', 'album', 'content_uri', 'provider']
  },
  pause: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'pause',
  },
  prev_song: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'prev',
  },
  next_song: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'next',
  },
  toggle: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'toggle',
  },
  shuffle: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'shuffle',
    argKeys: ['option'],
  },
  repeat: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'repeat',
    argKeys: ['option'],
  },
  seek: {
    _package: 'player',
    plugin: 'ctrl',
    method: 'seek',
  },

  // Volume
  setVolume: {
    _package: 'volume',
    plugin: 'ctrl',
    method: 'set_volume',
    argKeys: ['volume'],
  },
  getVolume: {
    _package: 'volume',
    plugin: 'ctrl',
    method: 'get_volume',
  },
  getMaxVolume: {
    _package: 'volume',
    plugin: 'ctrl',
    method: 'get_soft_max_volume',
  },
  setMaxVolume: {
    _package: 'volume',
    plugin: 'ctrl',
    method: 'set_soft_max_volume',
  },
  change_volume: {
    _package: 'volume',
    plugin: 'ctrl',
    method: 'change_volume',
    argKeys: ['step'],
  },
  toggleMuteVolume: {
    _package: 'volume',
    plugin: 'ctrl',
    method: 'mute',
  },
  getAudioOutputs: {
    _package: 'volume',
    plugin: 'ctrl',
    method: 'get_outputs',
  },
  setAudioOutput: {
    _package: 'volume',
    plugin: 'ctrl',
    method: 'set_output',
    argKeys: ['sink_index'],
  },
  toggle_output: {
    _package: 'volume',
    plugin: 'ctrl',
    method: 'toggle_output',
  },

  // Timers
  'timer_fade_volume.cancel': {
    _package: 'timers',
    plugin: 'timer_fade_volume',
    method: 'cancel',
  },
  'timer_fade_volume.get_state': {
    _package: 'timers',
    plugin: 'timer_fade_volume',
    method: 'get_state',
  },
  'timer_fade_volume': {
    _package: 'timers',
    plugin: 'timer_fade_volume',
    method: 'start',
    argKeys: ['wait_seconds', 'restart'],
    argDefaults: { restart: true },
  },
  'timer_shutdown.cancel': {
    _package: 'timers',
    plugin: 'timer_shutdown',
    method: 'cancel',
  },
  'timer_shutdown.get_state': {
    _package: 'timers',
    plugin: 'timer_shutdown',
    method: 'get_state',
  },
  'timer_shutdown': {
    _package: 'timers',
    plugin: 'timer_shutdown',
    method: 'start',
    argKeys: ['wait_seconds', 'restart'],
    argDefaults: { restart: true },
  },
  'timer_stop_player.cancel': {
    _package: 'timers',
    plugin: 'timer_stop_player',
    method: 'cancel',
  },
  'timer_stop_player.get_state': {
    _package: 'timers',
    plugin: 'timer_stop_player',
    method: 'get_state',
  },
  'timer_stop_player': {
    _package: 'timers',
    plugin: 'timer_stop_player',
    method: 'start',
    argKeys: ['wait_seconds', 'restart'],
    argDefaults: { restart: true },
  },


  'timer_idle_shutdown.cancel': {
    _package: 'timers',
    plugin: 'timer_idle_shutdown',
    method: 'cancel',
  },
  'timer_idle_shutdown.get_state': {
    _package: 'timers',
    plugin: 'timer_idle_shutdown',
    method: 'get_state',
  },
  'timer_idle_shutdown': {
    _package: 'timers',
    plugin: 'timer_idle_shutdown',
    method: 'start',
    argKeys: ['wait_seconds', 'restart'],
    argDefaults: { restart: true },
  },



  // Host
  getAutohotspotStatus: {
    _package: 'host',
    plugin: 'get_autohotspot_status',
  },
  startAutohotspot: {
    _package: 'host',
    plugin: 'start_autohotspot',
  },
  stopAutohotspot: {
    _package: 'host',
    plugin: 'stop_autohotspot',
  },
  getIpAddress: {
    _package: 'host',
    plugin: 'get_ip_address',
  },
  getDiskUsage: {
    _package: 'host',
    plugin: 'get_disk_usage',
  },
  reboot: {
    _package: 'host',
    plugin: 'reboot',
  },
  shutdown: {
    _package: 'host',
    plugin: 'shutdown',
  },
  say_my_ip: {
    _package: 'host',
    plugin: 'say_my_ip',
    argKeys: ['option'],
  },

  // Misc
  getAppSettings: {
    _package: 'misc',
    plugin: 'get_app_settings'
  },

  setAppSettings: {
    _package: 'misc',
    plugin: 'set_app_settings',
    argKeys: ['settings'],
  },

  getJellyfinSettings: {
    _package: 'misc',
    plugin: 'get_jellyfin_settings',
  },

  setJellyfinSettings: {
    _package: 'misc',
    plugin: 'set_jellyfin_settings',
    argKeys: ['settings'],
  },

  testJellyfinConnection: {
    _package: 'misc',
    plugin: 'test_jellyfin_connection',
    argKeys: ['host'],
  },

  getUsbStorageStatus: {
    _package: 'player',
    plugin: 'usb_storage',
    method: 'get_status',
  },

  unmountUsbStorage: {
    _package: 'player',
    plugin: 'usb_storage',
    method: 'unmount',
    argKeys: ['uuid'],
  },

  jellyfinOfflineStatus: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'get_status',
  },

  downloadJellyfinItems: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'download_items',
    argKeys: ['content_uris'],
  },

  prepareJellyfinCards: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'prepare_cards',
  },

  prepareJellyfinLibrary: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'prepare_library',
  },

  confirmJellyfinDownload: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'confirm_download',
    argKeys: ['request_id'],
  },

  cancelJellyfinDownload: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'cancel_download',
    argKeys: ['request_id'],
  },

  removeJellyfinItems: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'remove_items',
    argKeys: ['content_uris'],
  },

  clearJellyfinOffline: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'clear_all',
  },

  setJellyfinAutoSync: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'set_auto_sync_cards',
    argKeys: ['enabled'],
  },

  verifyJellyfinOffline: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'verify_offline',
  },

  getJellyfinStorageTargets: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'get_storage_targets',
  },

  changeJellyfinStorageTarget: {
    _package: 'player',
    plugin: 'jellyfin_offline',
    method: 'change_storage_target',
    argKeys: ['target', 'action'],
  },

  // MCP23017 buttons
  mcp23017Settings: {
    _package: 'mcp23017',
    plugin: 'ctrl',
    method: 'get_button_settings',
  },

  mcp23017SetButton: {
    _package: 'mcp23017',
    plugin: 'ctrl',
    method: 'set_button',
    argKeys: ['pin', 'action_id'],
  },

  mcp23017ClearButton: {
    _package: 'mcp23017',
    plugin: 'ctrl',
    method: 'clear_button',
    argKeys: ['pin'],
  },

  mcp23017StartLearn: {
    _package: 'mcp23017',
    plugin: 'ctrl',
    method: 'start_learn',
    argKeys: ['action_id'],
  },

  mcp23017LearnState: {
    _package: 'mcp23017',
    plugin: 'ctrl',
    method: 'get_learn_state',
  },

  mcp23017CancelLearn: {
    _package: 'mcp23017',
    plugin: 'ctrl',
    method: 'cancel_learn',
  },

  // Display
  displayStatus: {
    _package: 'display',
    plugin: 'status',
  },
  displaySetBrightness: {
    _package: 'display',
    plugin: 'set_brightness',
    argKeys: ['percent'],
  },
  displaySetDimBrightness: {
    _package: 'display',
    plugin: 'set_dim_brightness',
    argKeys: ['percent'],
  },
  displaySetTimeouts: {
    _package: 'display',
    plugin: 'set_timeouts',
    argKeys: ['dim_min', 'standby_min'],
  },
  displaySetMusicMode: {
    _package: 'display',
    plugin: 'set_music_mode',
    argKeys: ['mode'],
  },
  displaySetStandbyMechanic: {
    _package: 'display',
    plugin: 'set_standby_mechanic',
    argKeys: ['mechanic'],
  },
  displaySetPower: {
    _package: 'display',
    plugin: 'set_power',
    argKeys: ['on'],
  },
  // Synchronisation
  'sync_rfidcards_all': {
    _package: 'sync_rfidcards',
    plugin: 'ctrl',
    method: 'sync_all'
  },
  'sync_rfidcards_change_on_rfid_scan': {
    _package: 'sync_rfidcards',
    plugin: 'ctrl',
    method: 'sync_change_on_rfid_scan',
    argKeys: ['option']
  },


};

export default commands;
