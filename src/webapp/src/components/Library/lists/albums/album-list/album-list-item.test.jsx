import {
  afterEach,
  beforeEach,
  describe,
  expect,
  test,
  vi,
} from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import AppSettingsContext from '../../../../../context/appsettings/context';
import request from '../../../../../utils/request';
import AlbumListItem from './album-list-item';

vi.mock('../../../../../utils/request', () => ({
  default: vi.fn(),
}));

vi.mock('react-router-dom', () => ({
  Link: ({ to, children }) => <a href={to}>{children}</a>,
  useLocation: () => ({ search: '' }),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key, options = {}) => options.defaultValue || key,
  }),
}));

const jellyfinAlbum = {
  albumartist: 'Artist One',
  album: 'Album One',
  content_type: 'album',
  content_uri: 'service:jellyfin:album:album-1',
  cover_url: null,
  provider: 'jellyfin',
};

const renderItem = (props = {}) => render(
  <AppSettingsContext.Provider value={{ settings: { show_covers: true } }}>
    <AlbumListItem {...jellyfinAlbum} {...props} />
  </AppSettingsContext.Provider>,
);

describe('AlbumListItem cover resolution', () => {
  beforeEach(() => {
    request.mockReset();
    request.mockResolvedValue({
      result: { state: 'missing', url: null, retry_after: null },
      error: null,
    });
  });

  afterEach(() => {
    vi.clearAllMocks();
    vi.useRealTimers();
  });

  test('uses a provided cover_url without a getAlbumCover round-trip', () => {
    renderItem({ cover_url: '/cover-cache/jellyfin-album-1.jpg' });

    expect(screen.getByRole('img', { name: 'Cover' }))
      .toHaveAttribute('src', '/cover-cache/jellyfin-album-1.jpg');
    expect(request).not.toHaveBeenCalled();
  });

  test('fetches a missing cover through getAlbumCover', async () => {
    request.mockResolvedValue({
      result: {
        state: 'ready',
        url: '/cover-cache/jellyfin-album-1.jpg',
        retry_after: null,
      },
      error: null,
    });
    renderItem();

    expect(request).toHaveBeenCalledWith('getAlbumCover', {
      albumartist: 'Artist One',
      album: 'Album One',
      content_uri: 'service:jellyfin:album:album-1',
      provider: 'jellyfin',
    });
    await waitFor(() => {
      expect(screen.getByRole('img', { name: 'Cover' }))
        .toHaveAttribute('src', '/cover-cache/jellyfin-album-1.jpg');
    });
  });

  test('retries a pending cover after retry_after', async () => {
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
      return {
        result: {
          state: 'ready',
          url: '/cover-cache/jellyfin-album-1.jpg',
          retry_after: null,
        },
        error: null,
      };
    });
    renderItem();

    await act(async () => {});
    expect(screen.getByRole('img', { name: 'Cover' })).not.toHaveAttribute(
      'src', '/cover-cache/jellyfin-album-1.jpg');

    await act(async () => {
      vi.advanceTimersByTime(999);
    });
    expect(calls).toBe(1);
    await act(async () => {
      vi.advanceTimersByTime(1);
    });
    expect(calls).toBe(2);
    expect(screen.getByRole('img', { name: 'Cover' }))
      .toHaveAttribute('src', '/cover-cache/jellyfin-album-1.jpg');
  });

  test('waits at least one second for a shorter retry_after', async () => {
    vi.useFakeTimers();
    let calls = 0;
    request.mockImplementation(async () => {
      calls += 1;
      if (calls === 1) {
        return {
          result: { state: 'pending', url: null, retry_after: 0.2 },
          error: null,
        };
      }
      return {
        result: {
          state: 'ready',
          url: '/cover-cache/jellyfin-album-1.jpg',
          retry_after: null,
        },
        error: null,
      };
    });
    renderItem();

    await act(async () => {});
    await act(async () => {
      vi.advanceTimersByTime(999);
    });
    expect(calls).toBe(1);
    await act(async () => {
      vi.advanceTimersByTime(1);
    });
    expect(calls).toBe(2);
  });

  test('retries error results with exponential backoff', async () => {
    vi.useFakeTimers();
    let calls = 0;
    request.mockImplementation(async () => {
      calls += 1;
      if (calls <= 2) {
        return {
          result: { state: 'error', url: null, retry_after: null },
          error: null,
        };
      }
      return {
        result: {
          state: 'ready',
          url: '/cover-cache/jellyfin-album-1.jpg',
          retry_after: null,
        },
        error: null,
      };
    });
    renderItem();

    await act(async () => {});
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    expect(calls).toBe(2);
    await act(async () => {
      vi.advanceTimersByTime(1999);
    });
    expect(calls).toBe(2);
    await act(async () => {
      vi.advanceTimersByTime(1);
    });
    expect(calls).toBe(3);
  });

  test('shows the placeholder and stops after a missing result', async () => {
    vi.useFakeTimers();
    renderItem();

    await act(async () => {});
    expect(request).toHaveBeenCalledTimes(1);
    await act(async () => {
      vi.advanceTimersByTime(60000);
    });
    expect(request).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('img', { name: 'Cover' })).not.toHaveAttribute(
      'src', '/cover-cache/jellyfin-album-1.jpg');
  });

  test('stops polling when the item is unmounted', async () => {
    vi.useFakeTimers();
    request.mockResolvedValue({
      result: { state: 'pending', url: null, retry_after: 1 },
      error: null,
    });
    const { unmount } = renderItem();

    await act(async () => {});
    unmount();
    await act(async () => {
      vi.advanceTimersByTime(60000);
    });
    expect(request).toHaveBeenCalledTimes(1);
  });

  test('does not request covers when they are disabled', () => {
    render(
      <AppSettingsContext.Provider value={{ settings: { show_covers: false } }}>
        <AlbumListItem {...jellyfinAlbum} />
      </AppSettingsContext.Provider>,
    );

    expect(request).not.toHaveBeenCalled();
  });
});

describe('AlbumListItem as a row of a multiple choice', () => {
  beforeEach(() => {
    request.mockReset();
    request.mockResolvedValue({ result: null, error: null });
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  test('a row with onToggle carries a checkbox and reports the click once', async () => {
    const onToggle = vi.fn();
    const user = userEvent.setup();
    renderItem({ onToggle });

    await user.click(screen.getByRole('checkbox', { name: 'library.albums.select-item' }));

    expect(onToggle).toHaveBeenCalledTimes(1);
  });

  test('a row without onToggle is a link and carries no checkbox', () => {
    renderItem();

    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
    expect(screen.getByRole('link')).toBeInTheDocument();
  });

  test('a note stands beside the album', () => {
    renderItem({ note: 'bound', onToggle: () => {} });

    expect(screen.getByText('bound')).toBeInTheDocument();
  });
});
