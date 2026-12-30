import {
  afterEach,
  beforeEach,
  describe,
  expect,
  test,
  vi,
} from 'vitest';
import {
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import PubSubContext from '../../../context/pubsub/context';
import request from '../../../utils/request';
import SettingsUsbStorage from './index';

vi.mock('../../../utils/request', () => ({
  default: vi.fn(),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key) => key,
  }),
}));

const baseStatus = {
  service_available: true,
  mounts: [
    {
      uuid: 'ABCD-1234',
      label: 'MUSIC',
      device: '/dev/sdb1',
      fs_type: 'vfat',
      read_only: false,
      size_bytes: 32 * 1024 ** 3,
      free_bytes: 8 * 1024 ** 3,
      state: 'mounted',
    },
  ],
  errors: [],
  mount_root: '/music/usb',
  poll_interval_seconds: 2,
  debounce_seconds: 2,
  configuration_mismatch: false,
};

const pubsubValue = (state = {}) => ({
  setState: () => {},
  state,
});

const renderUsb = async (state = {}) => {
  const result = render(
    <PubSubContext.Provider value={pubsubValue(state)}>
      <SettingsUsbStorage />
    </PubSubContext.Provider>,
  );
  const header = screen.getByRole('button', {
    name: 'settings.usb-storage.title',
  });
  if (header.getAttribute('aria-expanded') === 'false') {
    await userEvent.setup().click(header);
  }
  return result;
};

describe('SettingsUsbStorage', () => {
  beforeEach(() => {
    window.localStorage.clear();
    request.mockReset();
    request.mockResolvedValue({ result: baseStatus, error: null });
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  test('loads and renders the mounted media', async () => {
    await renderUsb();

    expect(await screen.findByText('MUSIC')).toBeInTheDocument();
    expect(request).toHaveBeenCalledWith('getUsbStorageStatus');
    expect(screen.getByText('ABCD-1234')).toBeInTheDocument();
    expect(screen.getByText(/settings\.usb-storage\.used 24\.0 GB/))
      .toBeInTheDocument();
    expect(screen.getByText(/settings\.usb-storage\.free 8\.0 GB/))
      .toBeInTheDocument();
  });

  test('shows the service hint when the service is unavailable', async () => {
    request.mockResolvedValue({
      result: {
        ...baseStatus,
        service_available: false,
        configuration_mismatch: true,
        mounts: [],
      },
      error: null,
    });

    await renderUsb();

    expect(await screen.findByText(
      'settings.usb-storage.configuration-mismatch',
    )).toBeInTheDocument();
    expect(screen.queryByText('MUSIC')).not.toBeInTheDocument();
  });

  test('shows server errors from the status payload', async () => {
    request.mockResolvedValue({
      result: { ...baseStatus, errors: ['busy: ABCD-1234'] },
      error: null,
    });

    await renderUsb();

    expect(await screen.findByText('busy: ABCD-1234')).toBeInTheDocument();
    expect(screen.getByText('settings.usb-storage.errors.heading'))
      .toBeInTheDocument();
  });

  test('confirms and reports a busy eject', async () => {
    request.mockImplementation(async (command) => {
      if (command === 'getUsbStorageStatus') {
        return { result: baseStatus, error: null };
      }
      return { result: { ok: false, error: 'busy' }, error: null };
    });
    await renderUsb();
    await screen.findByText('MUSIC');

    await userEvent.setup().click(screen.getByRole('button', {
      name: 'settings.usb-storage.eject',
    }));
    const dialog = await screen.findByRole('dialog');
    await userEvent.setup().click(within(dialog).getByRole('button', {
      name: 'settings.usb-storage.eject-action',
    }));

    expect(await screen.findByText('settings.usb-storage.errors.busy'))
      .toBeInTheDocument();
    expect(request).toHaveBeenCalledWith('unmountUsbStorage', {
      uuid: 'ABCD-1234',
    });
  });

  test('ejects and reloads the status', async () => {
    request.mockImplementation(async (command) => {
      if (command === 'getUsbStorageStatus') {
        return { result: baseStatus, error: null };
      }
      return { result: { ok: true }, error: null };
    });
    await renderUsb();
    await screen.findByText('MUSIC');

    await userEvent.setup().click(screen.getByRole('button', {
      name: 'settings.usb-storage.eject',
    }));
    const dialog = await screen.findByRole('dialog');
    await userEvent.setup().click(within(dialog).getByRole('button', {
      name: 'settings.usb-storage.eject-action',
    }));

    await waitFor(() => {
      expect(request.mock.calls.filter(
        ([command]) => command === 'getUsbStorageStatus',
      ).length).toBeGreaterThanOrEqual(2);
    });
    expect(request).toHaveBeenCalledWith('unmountUsbStorage', {
      uuid: 'ABCD-1234',
    });
  });

  test('updates the list from the usb.storage event', async () => {
    const { rerender } = await renderUsb();
    await screen.findByText('MUSIC');

    rerender(
      <PubSubContext.Provider
        value={pubsubValue({
          'usb.storage': {
            ...baseStatus,
            mounts: [{ ...baseStatus.mounts[0], label: 'SECOND' }],
          },
        })}
      >
        <SettingsUsbStorage />
      </PubSubContext.Provider>,
    );

    expect(await screen.findByText('SECOND')).toBeInTheDocument();
    expect(screen.queryByText('MUSIC')).not.toBeInTheDocument();
  });
});
