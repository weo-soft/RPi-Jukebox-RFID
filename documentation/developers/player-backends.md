# Player Backends

The player package exposes one stable RPC and RFID-card contract while routing
content to one of several playback backends. The first registered backend is
the default for legacy calls that do not include a provider.

## Register A Backend

Create the backend during player initialization and register it with a stable,
lowercase identifier:

```python
coordinator.register_backend('streaming', backend)
```

Passing `make_active=True` selects the backend immediately. Normal content
playback selects a backend from the request's `provider`; switching stops the
previous backend first.

A backend may implement `set_active(active)`. The coordinator calls it whenever
selection changes so polling backends can publish `playerstatus` only while
active. Status payloads must include the backend identifier as `provider`.

## Playback That Outlives The Backend

Playback can survive the daemon: MPD restores its queue across a restart, so
content of a backend can already be playing when the daemon starts. That
content is reported by the backend that owns it — only that backend knows
its metadata and its artwork, and the Web App routes the cover lookup by the
`provider` of the published status. Such a backend checks for its content
after start-up and hands the status over:

```python
coordinator.adopt_backend('streaming')
```

`adopt_backend()` calls `set_active()` on the new and on the previous backend
like a selection does, but it does not stop the previous backend: the running
playback is taken over, not replaced. The check belongs in the background,
because at start-up neither the audio transport nor a remote server is
guaranteed to answer yet.
MPD also restores a queue whose playback had already finished. A backend must
therefore keep its own playback intent and start a restored entry only when
that intent says the playback was still active.

## Playback Contract

Provider-aware calls keep the existing command names:

```python
play_single(song_url, provider=None)
play_album(albumartist, album, content_uri=None, provider=None)
```

Cover lookup and catalog-detail calls accept the same provider metadata.
Calls without `provider` route to the default backend, preserving existing
RFID cards and local paths. Provider integrations must therefore store their
identifier alongside the stable content URI when creating a card action.

Folder playback, folder browsing, and local library updates route to the
default backend. The shared cover cache is owned by the coordinator:
`flush_coverart_cache(provider=None)` flushes one provider or all unpinned
entries without going through a backend. Transport controls such as pause,
next, seek, and volume continue to target the active backend.

A backend that streams audio over HTTP must give MPD a stable local URL that
contains no credentials. The Jellyfin backend signs item URLs through
`components/jellyfin/stream_proxy.py`; the access token stays inside the API
client and never enters the MPD queue or published state.

The same proxy resolves downloaded content before it contacts the server. When
the offline store holds a playable copy for the signed item id and the store
identity matches the configured Jellyfin host and user, the proxy serves the
local file with range support; otherwise it streams from Jellyfin. A missing or
unreadable local file is marked as an offline error and falls back to the
server. The proxy never decides whether a queue entry is skipped: the backend
builds the queue from the tracks that are either available offline or
reachable on the server. A fully offline album is queued from stored metadata
without a server request; a partial album uses the server track list when the
server answers and falls back to the playable local tracks otherwise.

`update(path=None)` and `update_wait(path=None)` accept an optional path
relative to the MPD music directory. The path is normalized and must stay
inside that directory; without a path the complete library is updated. The
USB storage manager uses this for targeted updates after a mount change and
falls back to a full update when the backend does not accept a path.

`play` optionally takes a position in the backend's current playlist:

```python
play(pos=None)
```

Without `pos` playback starts at the current position, which is the behaviour
of the argument-less call every existing client uses. With `pos` playback jumps
to that position, counting from 0, and leaves the rest of the playlist queued
so that next and previous keep working afterwards.

The coordinator forwards `pos` only when a caller provides it, so a backend
whose `play()` takes no arguments keeps serving every existing call and raises
`TypeError` only when a client actually requests a position. A backend without
an addressable playlist should raise `NotImplementedError` for a `pos` other
than `None` rather than ignore it, so that the limitation is visible to the
client instead of looking like a jump that silently did nothing.

## Cover Contract

Backends implement two provider-aware cover methods:

```python
get_album_cover(albumartist, album, content_uri=None, provider=None) -> dict
get_track_cover(song_url, provider=None) -> dict
```

The result is always a JSON-compatible object:

```json
{
  "state": "ready",
  "url": "/cover-cache/<sha256>.jpg",
  "retry_after": null
}
```

`state` is `ready`, `pending`, `missing`, or `error`. A `ready` result carries
a usable URL, either a shared cache URL or a provider's remote image URL.
`pending` and `error` include `retry_after` in seconds; `missing` has no URL
and is terminal for the requested cover version. An unknown provider remains
an RPC error. Cover lookups never block an RPC thread on the network: the
shared cache schedules the provider fetcher in its worker pool.

The coordinator owns one `CoverCache` from `jukebox/covercache.py`; player
initialization creates it and coordinator shutdown closes its workers. A
provider resolves a source key and version through the cache, which stores
image bytes once under `cover_cache.path` and can share the same blob between
providers and local files. Local files use their library-relative path,
Jellyfin albums use the album id with `ImageTags.Primary` as version, and
Spotify returns its remote URL as `ready` without a local file.

Cover URLs in catalog entries and player status are ready URLs only; clients
use the structured cover methods when the URL is `null`. The coordinator's
`flush_coverart_cache(provider=None)` empties one provider or all unpinned
entries and leaves other providers untouched.

The cache supports `pin(provider, source_key, version, fetcher)` and
`unpin(provider, source_key)`. Pinned entries are protected from LRU eviction,
pruning and a provider flush without `force`, so a downloaded Jellyfin album
keeps its cover while the server is unreachable. The Jellyfin offline manager
pins the album cover of every downloaded album and releases the pin when the
offline album is removed.

## Library Contract

Each catalog backend describes its Web App navigation through
`library_source()`:

```python
{
    'id': 'streaming',
    'label': 'Streaming',
    'views': [
        {
            'id': 'playlists',
            'label': 'Playlists',
            'kind': 'items',
            'content_types': ['playlist'],
        },
    ],
}
```

Use `kind: items` for catalog lists rendered with the shared item and track
views. The built-in local backend also uses `kind: folders` for file
management.

Implement `list_library_items(content_types=None)` and return entries in this
shape:

```python
{
    'provider': 'streaming',
    'content_type': 'playlist',
    'content_uri': 'service:playlist:stable-id',
    'albumartist': 'Owner or artist',
    'album': 'Display title',
    'cover_url': 'https://example.test/cover.jpg',
}
```

`content_uri` must remain stable because playback and RFID assignments retain
it. `cover_url` is a ready cover URL or `None`; the Web App obtains a missing
cover through the structured cover API and can start from a remote URL or the
shared cover cache.

The coordinator combines available sources and items for the overview while
isolating failures from optional catalogs. A request for one explicit provider
returns that provider's error to the caller.

When a backend supports offline content, its library items and track metadata
carry additive `offline_state`, `offline_bytes` and `can_download` fields. The
Jellyfin catalog also lists offline albums that are no longer part of the
persisted server catalog. `offline_state` is one of
`none`, `partial`, `queued`, `downloading`, `complete`, `stale`, `error` or
`orphaned`.

## Compatibility

The legacy `list_albums`, album/song lookup, and playback commands remain
available. Local album and song results now carry provider metadata, while
older clients can ignore the additional fields. Existing library URLs are
redirected to the source-aware routes.
