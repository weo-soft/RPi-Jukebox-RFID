# Playback History

The player keeps a SQLite database of playback sessions, play counts and the
last position of each media item. It records across all playback backends
(MPD, Jellyfin and Spotify) by subscribing to the published `playerstatus`
events. The recorder is started with the player plugin.

## Storage

The database lives in `shared/settings/playback_history.sqlite` by default and
is created with mode `0600`. The settings directory is part of the setup
backup, so the file is included when an existing installation is backed up.

Tables:

- `plays` — one row per playback session with media key, provider, title,
  artist, album, duration, start/end time, last position and a completion
  flag.
- `media` — one row per media key with the latest metadata, first and last
  play time, play count and the resume position.
- `meta` — schema version.

The media key is the provider-independent identifier from the player status:
the content URI for Jellyfin/Spotify, the music-library path for MPD.

## Configuration

In `jukebox.yaml`:

```yaml
history:
  enabled: true
  path: ../../shared/settings/playback_history.sqlite
  max_entries: 5000
  retention_days: 365
  progress_interval_seconds: 15
```

`max_entries` limits the number of play sessions; `0` disables the row limit.
`retention_days` removes sessions and media older than the configured number
of days; `0` keeps them. The progress interval controls how often the current
position is written while a track plays. Status events themselves do not
write to the database.

## RPC

The service is registered as the `history` plugin in the player package:

- `player.history.get_recent(limit=20)` — recent play sessions.
- `player.history.get_most_played(limit=20)` — media ordered by play count.
- `player.history.get_last()` — the most recently started media with its last
  known resume position.
- `player.history.get_stats()` — row counts, retention settings, database path
  and the currently active media key.

The resume position is persisted and returned by `get_last`. Automatic
resuming of a track is not performed by the history service; a client can use
the returned media key and position to start playback and seek.

## Backups

The setup stops the jukebox service before it collects the settings, so the
database is not written during the backup. `--restore-config` restores
`playback_history.sqlite` together with the YAML configuration files.
