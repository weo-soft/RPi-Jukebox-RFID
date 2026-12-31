import { useContext } from 'react';

import { render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, test, vi } from 'vitest';

import request from '../../utils/request';
import AppSettingsContext from './context';
import AppSettingsProvider from './index';

vi.mock('../../utils/request', () => ({ default: vi.fn() }));

const Probe = () => {
  const { isLoaded, settings } = useContext(AppSettingsContext);

  return (
    <>
      <span data-testid="loaded">{String(isLoaded)}</span>
      <span data-testid="covers">{String(settings.show_covers)}</span>
    </>
  );
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(console, 'error').mockImplementation(() => {});
});

afterEach(() => {
  vi.restoreAllMocks();
});

test('loads the settings on the first successful request', async () => {
  request.mockResolvedValue({ result: { show_covers: true } });

  render(
    <AppSettingsProvider retryDelayMs={0}>
      <Probe />
    </AppSettingsProvider>,
  );

  await waitFor(() => {
    expect(screen.getByTestId('loaded')).toHaveTextContent('true');
  });
  expect(screen.getByTestId('covers')).toHaveTextContent('true');
  expect(request).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledWith('getAppSettings');
});

test('retries after a failed request and stays unloaded meanwhile', async () => {
  let resolveSecond;
  request
    .mockResolvedValueOnce({ error: 'RPC request failed with HTTP 502.' })
    .mockImplementationOnce(() => new Promise((resolve) => {
      resolveSecond = resolve;
    }));

  render(
    <AppSettingsProvider retryDelayMs={0}>
      <Probe />
    </AppSettingsProvider>,
  );

  await waitFor(() => {
    expect(request).toHaveBeenCalledTimes(2);
  });
  expect(screen.getByTestId('loaded')).toHaveTextContent('false');

  resolveSecond({ result: { show_covers: true } });

  await waitFor(() => {
    expect(screen.getByTestId('loaded')).toHaveTextContent('true');
  });
  expect(screen.getByTestId('covers')).toHaveTextContent('true');
});
