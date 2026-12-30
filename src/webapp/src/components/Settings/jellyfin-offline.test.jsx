import {
  afterEach,
  beforeEach,
  describe,
  expect,
  test,
  vi,
} from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import PubSubContext from '../../context/pubsub/context';
import request from '../../utils/request';
import SettingsJellyfinOffline from './jellyfin-offline';

vi.mock('../../utils/request', () => ({
  default: vi.fn(),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key, options = {}) => options.defaultValue || key,
  }),
}));

const status = {
  can_download: true,
  identity_ok: true,
  auto_sync_cards: false,
  used_bytes: 1024,
  free_bytes: 1000000,
  min_free_bytes: 2048,
  track_states: {
    complete: 2,
    stale: 1,
    queued: 0,
    downloading: 0,
    error: 0,
    orphaned: 0,
  },
  requests: [],
  storage_target: 'internal',
  storage_available: true,
  storage_error: null,
};

const targets = {
  target: 'internal',
  storage_available: true,
  storage_error: null,
  used_bytes: 1024,
  free_bytes: 1000000,
  min_free_bytes: 2048,
  targets: [
    { target: 'internal', available: true, free_bytes: 1000000 },
    {
      target: 'usb:USB-1',
      available: true,
      label: 'MUSIC',
      free_bytes: 5000000,
    },
  ],
};

const prepareResult = (kind, requestId) => ({
  ...status,
  ok: true,
  request_id: requestId,
  requests: [{
    id: requestId,
    kind,
    state: 'awaiting_confirmation',
    total_items: 3,
    done_items: 0,
    total_bytes: 3000,
    error: null,
  }],
});

const renderSection = (published = {}, overrides = {}) => render(
  <PubSubContext.Provider value={{ state: published }}>
    <SettingsJellyfinOffline {...overrides} />
  </PubSubContext.Provider>,
);

describe('Jellyfin offline settings section', () => {
  let statusResponse;

  beforeEach(() => {
    window.localStorage.setItem(
      'settingsCollapsedSections', JSON.stringify([]));
    statusResponse = { ...status };
    request.mockReset();
    request.mockImplementation(async (command, payload) => {
      if (command === 'jellyfinOfflineStatus') {
        return { result: statusResponse, error: null };
      }
      if (command === 'getJellyfinStorageTargets') {
        return { result: targets, error: null };
      }
      if (command === 'prepareJellyfinLibrary') {
        return { result: prepareResult('library', 7), error: null };
      }
      if (command === 'prepareJellyfinCards') {
        return { result: prepareResult('cards', 8), error: null };
      }
      if (command === 'confirmJellyfinDownload') {
        return { result: { ...status, ok: true, request_id: 7 }, error: null };
      }
      if (command === 'setJellyfinAutoSync') {
        return {
          result: { ...status, auto_sync_cards: payload.enabled, ok: true },
          error: null,
        };
      }
      if (command === 'clearJellyfinOffline') {
        return { result: { ...status, ok: true, used_bytes: 0 }, error: null };
      }
      if (command === 'changeJellyfinStorageTarget') {
        return {
          result: {
            ...status,
            ok: true,
            storage_target: payload.target,
          },
          error: null,
        };
      }
      return { result: { ok: true }, error: null };
    });
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  test('shows usage, warnings and request state', async () => {
    renderSection();

    expect(await screen.findByText('settings.jellyfin-offline.used'))
      .toBeInTheDocument();
    expect(screen.getByText('settings.jellyfin-offline.free'))
      .toBeInTheDocument();
    expect(screen.getByText('settings.jellyfin-offline.complete'))
      .toBeInTheDocument();
    expect(screen.getByText('settings.jellyfin-offline.no-requests'))
      .toBeInTheDocument();
    expect(request).toHaveBeenCalledWith('jellyfinOfflineStatus');
    expect(request).toHaveBeenCalledWith('getJellyfinStorageTargets');
  });

  test('shows storage, identity and permission warnings', async () => {
    statusResponse = {
      ...status,
      storage_available: false,
      storage_error: 'unavailable',
      identity_ok: false,
      can_download: false,
    };
    renderSection();

    expect(await screen.findByText(
      /settings\.jellyfin-offline\.storage-unavailable/)).toBeInTheDocument();
    expect(screen.getByText(
      'settings.jellyfin-offline.identity-mismatch')).toBeInTheDocument();
    expect(screen.getByText(
      'settings.jellyfin-offline.can-download-false')).toBeInTheDocument();
    expect(screen.getByRole('button', {
      name: 'settings.jellyfin-offline.download-library',
    })).toBeDisabled();
  });

  test('prepares the library and confirms the preflight dialog', async () => {
    const user = userEvent.setup();
    renderSection();

    await user.click(await screen.findByRole('button', {
      name: 'settings.jellyfin-offline.download-library',
    }));
    expect(request).toHaveBeenCalledWith('prepareJellyfinLibrary');
    expect(await screen.findByText(
      'settings.jellyfin-offline.preflight-title')).toBeInTheDocument();
    await user.click(screen.getByRole('button', {
      name: 'settings.jellyfin-offline.confirm',
    }));

    expect(request).toHaveBeenCalledWith('confirmJellyfinDownload', {
      request_id: 7,
    });
  });

  test('toggles card auto-sync', async () => {
    const user = userEvent.setup();
    renderSection();
    const toggle = await screen.findByRole('switch');

    await user.click(toggle);

    expect(request).toHaveBeenCalledWith('setJellyfinAutoSync', {
      enabled: true,
    });
  });

  test('clears all offline data after confirmation', async () => {
    const user = userEvent.setup();
    renderSection();

    await user.click(await screen.findByRole('button', {
      name: 'settings.jellyfin-offline.clear',
    }));
    await user.click(screen.getByRole('button', {
      name: 'settings.jellyfin-offline.clear-confirm',
    }));

    await waitFor(() => {
      expect(request).toHaveBeenCalledWith('clearJellyfinOffline');
    });
  });

  test('asks how to handle existing data when the target changes', async () => {
    const user = userEvent.setup();
    renderSection();
    const select = await screen.findByRole('combobox', {
      name: 'settings.jellyfin-offline.target',
    });

    fireEvent.mouseDown(select);
    await user.click(await screen.findByText('MUSIC'));
    expect(await screen.findByText(
      'settings.jellyfin-offline.target-dialog-title')).toBeInTheDocument();
    await user.click(screen.getByRole('button', {
      name: 'settings.jellyfin-offline.migrate',
    }));

    expect(request).toHaveBeenCalledWith('changeJellyfinStorageTarget', {
      target: 'usb:USB-1',
      action: 'migrate',
    });
  });

  test('updates the status from the published event', async () => {
    renderSection();
    await screen.findByText('settings.jellyfin-offline.used');

    renderSection({
      'jellyfin.offline': { ...status, auto_sync_cards: true },
    });

    await waitFor(() => {
      expect(screen.getAllByRole('switch')
        .some((toggle) => toggle.checked)).toBe(true);
    });
  });
});
