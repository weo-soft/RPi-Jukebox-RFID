import {
  afterEach,
  beforeEach,
  describe,
  expect,
  test,
  vi,
} from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';

import AppSettingsContext from '../../context/appsettings/context';
import PlayerContext from '../../context/player/context';
import request from '../../utils/request';
import Player from './index';

vi.mock('../../utils/request', () => ({
  default: vi.fn(),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key) => key,
  }),
}));

// The transport sub-components are not part of the Jellyfin cover flow and
// would otherwise trigger unrelated RPC requests (e.g. getVolume).
vi.mock('./controls', () => ({ default: () => null }));
vi.mock('./display', () => ({ default: () => null }));
vi.mock('./seekbar', () => ({ default: () => null }));
vi.mock('./volume', () => ({ default: () => null }));

const renderPlayer = (playerstatus) => render(
  <AppSettingsContext.Provider value={{ settings: { show_covers: true } }}>
    <PlayerContext.Provider value={{ state: { playerstatus }, setState: vi.fn() }}>
      <Player />
    </PlayerContext.Provider>
  </AppSettingsContext.Provider>,
);

const readyCover = {
  state: 'ready',
  url: '/cover-cache/jellyfin-track-1.jpg',
  retry_after: null,
};

describe('Player with a Jellyfin status', () => {
  beforeEach(() => {
    request.mockReset();
    request.mockResolvedValue({ result: null, error: null });
  });

  afterEach(() => {
    vi.clearAllMocks();
    vi.useRealTimers();
  });

  test('uses the prefixed cover_url verbatim without a getTrackCover round-trip', async () => {
    renderPlayer({
      provider: 'jellyfin',
      file: 'service:jellyfin:track:track-1',
      cover_url: '/cover-cache/jellyfin-track-1.jpg',
    });

    const cover = await screen.findByRole('img', { name: 'player.cover.title' });
    expect(cover).toHaveAttribute('src', '/cover-cache/jellyfin-track-1.jpg');
    expect(request).not.toHaveBeenCalled();
  });

  test('fetches the cover through getTrackCover and uses the returned URL', async () => {
    request.mockResolvedValue({ result: readyCover, error: null });
    renderPlayer({
      provider: 'jellyfin',
      file: 'service:jellyfin:track:track-1',
      cover_url: null,
    });

    expect(request).toHaveBeenCalledWith('getTrackCover', {
      song_url: 'service:jellyfin:track:track-1',
      provider: 'jellyfin',
    });
    await waitFor(() => {
      expect(screen.getByRole('img', { name: 'player.cover.title' }))
        .toHaveAttribute('src', '/cover-cache/jellyfin-track-1.jpg');
    });
  });

  test('keeps the skeleton while a pending cover is retried', async () => {
    vi.useFakeTimers();
    let calls = 0;
    request.mockImplementation(async () => {
      calls += 1;
      if (calls === 1) {
        return {
          result: { state: 'pending', url: null, retry_after: 1 },
          error: null,
        };
      }
      return { result: readyCover, error: null };
    });
    renderPlayer({
      provider: 'jellyfin',
      file: 'service:jellyfin:track:track-1',
      cover_url: null,
    });

    await act(async () => {});
    expect(screen.getByTestId('cover-skeleton')).toBeInTheDocument();
    await act(async () => {
      vi.advanceTimersByTime(999);
    });
    expect(calls).toBe(1);
    expect(screen.getByTestId('cover-skeleton')).toBeInTheDocument();

    await act(async () => {
      vi.advanceTimersByTime(1);
    });
    expect(calls).toBe(2);
    expect(screen.queryByTestId('cover-skeleton')).not.toBeInTheDocument();
    expect(screen.getByRole('img', { name: 'player.cover.title' }))
      .toHaveAttribute('src', '/cover-cache/jellyfin-track-1.jpg');
  });

  test('shows the placeholder after a missing cover', async () => {
    request.mockResolvedValue({
      result: { state: 'missing', url: null, retry_after: null },
      error: null,
    });
    renderPlayer({
      provider: 'jellyfin',
      file: 'service:jellyfin:track:track-1',
      cover_url: null,
    });

    await waitFor(() => {
      expect(screen.queryByTestId('cover-skeleton')).not.toBeInTheDocument();
    });
    expect(screen.queryByRole('img', { name: 'player.cover.title' }))
      .not.toBeInTheDocument();
  });
});
