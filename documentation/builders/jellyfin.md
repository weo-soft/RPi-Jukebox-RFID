# Jellyfin

Phoniebox can use a Jellyfin media server as an additional music source.
The Jellyfin player backend streams audio through MPD — no extra playback
daemon is installed. MPD plays signed URLs from a local stream proxy, so the
Jellyfin access token never enters the MPD queue or state.

## Requirements

- A Jellyfin server **12.0 or newer** with a music library.
- `EnableLegacyAuthorization` disabled on the server. That is the factory
  default of 12.0, and the server migration
  `20260531160000_DisableLegacyAuthorization` sets it on upgrade.
- A Jellyfin user with access to the music library. A dedicated Phoniebox user
  is recommended: the login token inherits that user's library permissions, so
  a restricted user only ever sees the albums that user may access.
- The user must be allowed to sign in from this device. Without the
  "Allow access from all devices" permission the server rejects the login, and
  the device id shown in the Jellyfin device list has to be added to the
  allowed devices.
- The user must be allowed to download media
  (`EnableContentDownloading`). Without that permission the offline actions are
  disabled in the Web App and a direct request reports a clear error.

API keys are not supported. Jellyfin 12 passes them through unrestricted, so an
API key would bypass every library permission.

## Installation

Choose **Custom** as setup type and select **Jellyfin** in the extras. At the
end of the installation, the installer asks for:

1. **Server URL** — e.g. `http://jellyfin.local:8096`
2. **Username** and **password** of the Jellyfin user

The installer enables the plugin, writes the server URL and username into
`jukebox.yaml`, and stores the password in the owner-only secret file
`shared/secrets/jellyfin.json`. An existing token file, device id and signing
key are kept when the installer runs again.
In a non-interactive installation set `ENABLE_JELLYFIN=true` together with
`JELLYFIN_HOST`, `JELLYFIN_USERNAME` and `JELLYFIN_PASSWORD`; see the
[installation guide](installation.md#non-interactive-installation).

## Manual configuration

```yaml
# shared/settings/jukebox.yaml
secrets:
  path: ../../shared/secrets
cover_cache:
  path: ../../shared/cache/covers
players:
  jellyfin:
    enabled: true
    host: "http://jellyfin.local:8096"
    fallback_host: "https://jellyfin.example.org"  # optional
    username: "phoniebox"
    token_file: ../../shared/settings/jellyfin_token.json
    device_id: ""            # optional: set explicitly on a cloned SD card
    catalog_cache_file: ../../shared/cache/jellyfin/catalog.sqlite
    catalog_cache_ttl: 300   # optional: seconds the album catalog is cached (default 300)
    request_timeout: 30      # optional: seconds to wait for server responses (default 30)
    cover_max_size: 300      # optional: maximum cover width/height in pixels (default 300)
    offline:
      path: ../../shared/media/jellyfin  # internal offline store
      target: internal                   # internal or usb:<uuid>
      download_workers: 2                # 1-4 parallel track downloads
      auto_sync_cards: false             # automatic download for Jellyfin cards
      min_free_mb: 200                   # free space that must remain
    stream_proxy:
      bind_address: 127.0.0.1
      port: 5557
      public_url: http://127.0.0.1:5557
```

The password is not part of `jukebox.yaml`. Set it through the installer or
through **Settings → Jellyfin**, which writes it to the secret store and
removes any legacy `players.jellyfin.password` entry. The shipped default
configuration also contains the cache, timeout and stream proxy keys, so they
are present in a new installation and can be tuned without a code change.

`token_file` holds the access token together with the server host, user name
and device id it was issued for, and is created with owner-only permissions.
Set `device_id` explicitly on a cloned SD card image or when several boxes
share the same Jellyfin user — the copy then signs in as a device of its own.
A changed host, user name, device id or password makes the box sign in again;
changing the password through Settings or the installer clears the stored
token. The owner-only secret store also keeps the stream signing key
(`stream_key`), which keeps stream URLs in the MPD queue stable across
restarts.

Restart the daemon: `sudo systemctl restart jukebox-daemon`

### Server address fallback

`host` is the preferred address and the identity of the server. The optional
`fallback_host` names a second base URL for the same Jellyfin server and the
same user. Leave it empty to use only the preferred address.

- The preferred address is always tried first. The fallback is used when the
  preferred address cannot be reached on the transport layer: connection, DNS,
  TLS or socket errors, a timeout before the response headers arrive, HTTP
  502, 503 or 504, or a transport error while reading a buffered JSON or cover
  response. HTTP 401, 403, 404, 429 and 500 do not switch the address. A 401
  still triggers the usual single re-login.
- After a failed preferred address, it is skipped for 60 seconds while the
  fallback is used. When the interval has elapsed, the next request tries the
  preferred address again; a successful response clears the failure state.
  With a single address the behavior is unchanged.
- With a fallback configured, each connection attempt waits at most 3 seconds
  (or `request_timeout` when that is shorter); `request_timeout` still limits
  the response read.
- A stream that is already playing is not moved to the other address. The
  address is chosen until the response headers arrive; a new request, a new
  title or a new playback attempt uses the reachable address. The MPD queue
  keeps the local stream-proxy URLs either way.
- Token, catalog, cover and offline data stay bound to `host`. Switching
  between the two addresses does not change that identity; changing `host`
  itself still requires a fresh login.
- Both addresses are treated as the same server. The box does not verify that
  they reach the same Jellyfin instance. Configure both addresses for the
  same server and user and prefer HTTPS for the fallback address.

The addresses are configured under **Settings → Jellyfin** in two separate
fields, each with its own connection test. They take effect after a daemon
restart. The installer asks for the optional fallback address after the
server URL; in a non-interactive installation set `JELLYFIN_FALLBACK_HOST`.
An empty or missing installer value keeps an existing entry. To remove an
entry, clear the field in the Web App or edit `jukebox.yaml`.

The connection test probes a full address with a scheme first on that
scheme's default port (443 for HTTPS, 80 for HTTP) and then on the Jellyfin
standard ports 8096 and 8920. An address without a scheme is probed over both
schemes with the Jellyfin ports. The daemon always uses the configured
address itself, without adding a port.

## Use

### Web App

Open the **Library** page. A **Jellyfin** source tab appears with
**Albums**. Browse, play, and create RFID cards as with the local library.

The plugin is configured under **Settings → Jellyfin**: preferred server
address, optional fallback server address, username, password, catalog cache
TTL and request timeout. The password is never displayed; enter a new value
to change it. The stream proxy remains on the loopback interface unless
configured otherwise; see the stream proxy note under
[Known limitations](#known-limitations).

### Offline playback

Jellyfin albums and tracks can be stored locally. Offline reports live under
**Settings → Jellyfin offline**, and album and track rows in the Jellyfin
library show an offline badge with download and remove actions. The existing
album multi-selection offers the same actions for several albums.

- Files are stored by default under `shared/media/jellyfin` with the index
  `index.sqlite`; an optional USB target keeps files and index together under
  `.phoniebox/jellyfin-offline` on the mounted medium. They are not part of the
  local MPD library and do not appear as additional albums in the Local tab.
- Downloads use the Jellyfin download endpoint for the original file. The
  preflight for all cards and for the complete library shows the item count, the
  size when known and the free space before anything is downloaded.
- A requested track is played from the local copy first. Missing tracks are
  streamed while the server is reachable; when it is unreachable only the
  downloaded tracks are played and missing ones are reported in the log.
- An interrupted download survives a daemon restart. `.part` files are resumed
  with an HTTP range request when the track is unchanged; otherwise the file is
  loaded again.
- **Settings → Jellyfin offline** shows storage use, free space, track counters
  and the current and recent requests, and offers the manual actions. Stale
  detection marks a local copy as `stale` when the Jellyfin metadata changes;
  the local copy stays playable until it is downloaded again. An item removed
  from the server is marked `orphaned` and its file stays until it is deleted.
- Automatic card sync is off by default. When enabled, new or missing Jellyfin
  cards are downloaded automatically; stale copies are only replaced by an
  explicit action. The complete library is only downloaded by an explicit
  action.
- Offline content is removed only manually. There is no automatic eviction, and
  before every track the configured free-space reserve is checked. Deleting a
  card does not delete its offline content.
- A USB target is selected explicitly. Before changing it, the Web App asks
  whether the old content should be migrated, left in place or deleted. A
  missing mount makes the target unavailable without losing data; after the
  medium is plugged in again, the same content is available again.

### After a restart

MPD restores its queue when it starts. A Jellyfin album that was still playing
when the box was shut down keeps playing after a reboot or a
`systemctl restart jukebox-daemon`; an album that had already finished is not
started again. The Jellyfin backend claims the restored queue within a few
seconds: the Start view then shows the track metadata and the album cover from
the local cover cache, as before the restart. Covers that were downloaded once
are reused and are not fetched again; only a cover that is still missing is
downloaded. The album catalog is persisted in
`shared/cache/jellyfin/catalog.sqlite` and covers live in the shared cache
under `shared/cache/covers`; both are regenerable.

### Stream start retries

MPD starts the next Jellyfin stream on its own. If the stream fails to open,
MPD leaves the title as the current song with playback stopped. The Jellyfin
backend restarts the same queue entry after 2, 5 and 15 seconds, at most three
times. A title that stays at the same playback position for 10 seconds while
MPD reports `play` is stopped and restarted in the same way. A normal end of
the queue, pause, an explicit stop, a backend switch or an explicit transport
command does not start a retry. After the last failed retry the title stays
stopped and the log names the item id and provider without the stream URL.
A finished queue also records that playback is stopped, so a later restart
does not start it again.

### RFID cards

```yaml
# shared/settings/cards.yaml
rfid_card_01:
  provider: "jellyfin"
  value: "service:jellyfin:album:<itemid>"

# or a single track:
rfid_card_02:
  provider: "jellyfin"
  value: "service:jellyfin:track:<itemid>"
```

## Troubleshooting

- **"No Jellyfin source tab"** — `players.jellyfin.enabled` is not `true`,
  wrong server URL, or the daemon needs a restart.
- **"Jellyfin rejected the credentials"** — check username and password and
  that the server is reachable from the Phoniebox.
- **"User is not allowed access from this device"** — the Jellyfin user may not
  sign in from this device. Allow all devices for that user, or add the device
  id from the Jellyfin device list to its allowed devices.
- **Playback starts but no sound** — check MPD audio output (Jellyfin streams
  are played by MPD).
- **Jellyfin source shows an error while local library works** — the Jellyfin
  server is offline or unreachable; the local MPD library is unaffected.
- **The fallback address is not used** — the preferred address answered an
  HTTP error. Only transport failures and HTTP 502, 503 or 504 switch the
  address; 401, 403, 404, 429 and 500 do not. A running stream is not moved,
  so start a new title after the connection loss.
- **Cover and title of the restored song are missing after a restart** — the
  album cover is looked up as soon as the Jellyfin server answers. A server
  that is unreachable while the box boots delays that by up to a minute per
  attempt, and the cover itself is then served from the local cache.
- **Large library (1000+ albums) times out on first open** — building the
  album catalog takes several seconds per page (500 albums). The daemon warms
  the catalog in the background at start-up; a library request does not wait
  for a full fetch and is served from the stored or available catalog while a
  refresh runs. If you still see a timeout, check
  `players.jellyfin.request_timeout` (each page request must finish within it)
  and that the Jellyfin server is not busy scanning.
- **Offline download actions are disabled** — the Jellyfin user is missing the
  "Allow media downloads" permission (`EnableContentDownloading`), or the
  configured storage target is unavailable.
- **An offline album plays only some tracks** — the remaining tracks were not
  downloaded yet. With a reachable server they are streamed; without it they are
  skipped and the log names the missing tracks.
- **The offline store shows an identity warning** — the stored index belongs to
  another Jellyfin host or user. Files remain on disk, but they are neither
  played nor reported as complete until the original identity is configured
  again or the content is deleted.

## Known limitations

- Playlists are not yet supported (Albums only).
- The stream proxy listens on `127.0.0.1:5557` by default. When MPD runs in a
  container, configure `stream_proxy.bind_address` and a `public_url` reachable
  from that container (the Docker override uses `0.0.0.0` and
  `http://jukebox:5557`). Do not publish port 5557 to the network.
- Re-adding an item after a library re-scan on the Jellyfin server may change
  its item ID and invalidate previously stored card values.
