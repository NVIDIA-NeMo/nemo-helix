// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { checkPlatformHealth, PLATFORM_HEALTH_RETRY_INTERVAL_MS } from '@studio/api/platformHealth';
import { useConnectionStatus } from '@studio/hooks/useConnectionStatus';
import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
  onlineManager,
} from '@tanstack/react-query';
import { act, renderHook } from '@testing-library/react';
import { AxiosError } from 'axios';
import type { FC, PropsWithChildren } from 'react';

vi.mock('@studio/api/platformHealth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/api/platformHealth')>()),
  checkPlatformHealth: vi.fn(),
}));

const probe = vi.mocked(checkPlatformHealth);
const networkError = () => new AxiosError('Network Error', 'ERR_NETWORK');
const httpError = (status: number) =>
  new AxiosError('failed', 'ERR_BAD_RESPONSE', undefined, undefined, {
    status,
    data: {},
    statusText: '',
    headers: {},
    config: {} as never,
  });

let client: QueryClient;
const wrapper: FC<PropsWithChildren> = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

const setup = () => renderHook(() => useConnectionStatus(), { wrapper });
// useQuery hands results to React on a deferred batch, so flush slightly past 0.
const settle = () => act(() => vi.advanceTimersByTimeAsync(10));
const failQuery = async (key: string, error: Error) => {
  await client
    .fetchQuery({ queryKey: [key], queryFn: () => Promise.reject(error), retry: false })
    .catch(() => {});
  await settle();
};

describe('useConnectionStatus', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    probe.mockReset();
  });
  afterEach(() => {
    act(() => onlineManager.setOnline(true));
    client.clear();
    vi.useRealTimers();
  });

  it('starts online', () => {
    expect(setup().result.current).toBe('online');
  });

  it('follows the browser online state', () => {
    const { result } = setup();
    act(() => onlineManager.setOnline(false));
    expect(result.current).toBe('offline');
    act(() => onlineManager.setOnline(true));
    expect(result.current).toBe('online');
  });

  it('stays online when a single network failure is followed by a live probe', async () => {
    probe.mockResolvedValue('live');
    const { result } = setup();
    await failQuery('a', networkError());
    expect(probe).toHaveBeenCalledTimes(1);
    expect(result.current).toBe('online');
  });

  it('is unreachable when the probe cannot reach the platform', async () => {
    probe.mockResolvedValue('unreachable');
    const { result } = setup();
    await failQuery('a', networkError());
    expect(result.current).toBe('unreachable');
  });

  // A proxy or load balancer in front of a dead platform answers for it with 502/503/504.
  it.each([502, 503, 504])(
    'is unreachable when a %s gateway error cannot be probed through',
    async (status) => {
      probe.mockResolvedValue('unreachable');
      const { result } = setup();
      await failQuery('a', httpError(status));
      expect(probe).toHaveBeenCalledTimes(1);
      expect(result.current).toBe('unreachable');
    }
  );

  it.each([
    ['404', httpError(404)],
    ['500', httpError(500)],
    ['canceled', new AxiosError('canceled', 'ERR_CANCELED')],
  ])('does not probe for a %s failure', async (_name, error) => {
    const { result } = setup();
    await failQuery('a', error);
    expect(probe).not.toHaveBeenCalled();
    expect(result.current).toBe('online');
  });

  it('re-polls while unreachable, then recovers and refetches failed queries', async () => {
    probe.mockResolvedValue('unreachable');
    const { result } = setup();
    const queryFn = vi.fn().mockRejectedValueOnce(networkError()).mockResolvedValue('ok');
    const unsubscribe = new QueryObserver(client, {
      queryKey: ['other'],
      queryFn,
      retry: false,
    }).subscribe(() => {});
    await settle();
    expect(result.current).toBe('unreachable');
    const calls = probe.mock.calls.length;

    probe.mockResolvedValue('live');
    await act(() => vi.advanceTimersByTimeAsync(PLATFORM_HEALTH_RETRY_INTERVAL_MS));
    expect(probe.mock.calls.length).toBeGreaterThan(calls);
    expect(result.current).toBe('online');
    expect(queryFn).toHaveBeenCalledTimes(2);
    unsubscribe();
  });

  it('still refetches failed queries when it mounts while the cached probe is unreachable', async () => {
    const queryFn = vi.fn().mockRejectedValueOnce(networkError()).mockResolvedValue('ok');
    const unsubscribe = new QueryObserver(client, {
      queryKey: ['other'],
      queryFn,
      retry: false,
    }).subscribe(() => {});
    await settle();
    // A previous mount saw the outage; this one (e.g. after an auth-error view) starts mid-outage.
    client.setQueryData(['connection-probe'], 'unreachable');
    probe.mockResolvedValue('live');
    const { result } = setup();
    expect(result.current).toBe('unreachable');

    await act(() => vi.advanceTimersByTimeAsync(PLATFORM_HEALTH_RETRY_INTERVAL_MS));
    await settle();
    expect(result.current).toBe('online');
    expect(queryFn).toHaveBeenCalledTimes(2);
    unsubscribe();
  });

  it('probes after a mutation network error', async () => {
    probe.mockResolvedValue('unreachable');
    const { result } = setup();
    await client
      .getMutationCache()
      .build(client, { mutationFn: () => Promise.reject(networkError()) })
      .execute(undefined)
      .catch(() => {});
    await settle();
    expect(probe).toHaveBeenCalledTimes(1);
    expect(result.current).toBe('unreachable');
  });

  it('probes once for simultaneous network errors', async () => {
    probe.mockResolvedValue('live');
    setup();
    await Promise.all([
      client
        .fetchQuery({ queryKey: ['a'], queryFn: () => Promise.reject(networkError()) })
        .catch(() => {}),
      client
        .fetchQuery({ queryKey: ['b'], queryFn: () => Promise.reject(networkError()) })
        .catch(() => {}),
    ]);
    await settle();
    expect(probe).toHaveBeenCalledTimes(1);
  });

  it('reports offline even when the probe says unreachable', async () => {
    probe.mockResolvedValue('unreachable');
    const { result } = setup();
    await failQuery('a', networkError());
    act(() => onlineManager.setOnline(false));
    expect(result.current).toBe('offline');
  });

  it('does not probe again when an errored query merely starts refetching', async () => {
    probe.mockResolvedValue('live');
    setup();
    const queryFn = vi
      .fn()
      .mockResolvedValueOnce('ok')
      .mockRejectedValueOnce(networkError())
      .mockReturnValue(new Promise(() => {}));
    await client.fetchQuery({ queryKey: ['a'], queryFn, retry: false });
    await client.fetchQuery({ queryKey: ['a'], queryFn, retry: false }).catch(() => {});
    await settle();
    expect(probe).toHaveBeenCalledTimes(1);

    // Refetch begins: state stays `error` (stale error, data kept) but nothing new has failed.
    const refetch = client.fetchQuery({ queryKey: ['a'], queryFn, retry: false }).catch(() => {});
    await settle();
    expect(client.getQueryState(['a'])?.fetchStatus).toBe('fetching');
    expect(probe).toHaveBeenCalledTimes(1);
    client.clear();
    await refetch;
  });

  it('probes on the first failure without waiting for retries to finish', async () => {
    probe.mockResolvedValue('live');
    setup();
    const pending = client
      .fetchQuery({
        queryKey: ['a'],
        queryFn: () => Promise.reject(networkError()),
        retry: 2,
        retryDelay: 1000,
      })
      .catch(() => {});
    await settle();
    expect(probe).toHaveBeenCalledTimes(1);
    client.clear();
    await pending;
  });

  it('does not refetch the platform guard query on recovery', async () => {
    probe.mockResolvedValue('unreachable');
    const { result } = setup();
    const guardFn = vi.fn().mockResolvedValue('live');
    const otherFn = vi.fn().mockRejectedValueOnce(networkError()).mockResolvedValue('ok');
    const unsubscribeGuard = new QueryObserver(client, {
      queryKey: ['platform-health'],
      queryFn: guardFn,
      retry: false,
    }).subscribe(() => {});
    const unsubscribeOther = new QueryObserver(client, {
      queryKey: ['other'],
      queryFn: otherFn,
      retry: false,
    }).subscribe(() => {});
    await settle();
    expect(result.current).toBe('unreachable');
    const guardCalls = guardFn.mock.calls.length;

    probe.mockResolvedValue('live');
    await act(() => vi.advanceTimersByTimeAsync(PLATFORM_HEALTH_RETRY_INTERVAL_MS));
    expect(result.current).toBe('online');
    expect(otherFn).toHaveBeenCalledTimes(2);
    expect(guardFn).toHaveBeenCalledTimes(guardCalls);
    unsubscribeGuard();
    unsubscribeOther();
  });

  it('clears a stale unreachable state when the browser reconnects', async () => {
    probe.mockResolvedValue('unreachable');
    const { result } = setup();
    await failQuery('a', networkError());
    expect(result.current).toBe('unreachable');

    act(() => onlineManager.setOnline(false));
    expect(result.current).toBe('offline');
    probe.mockResolvedValue('live');
    act(() => onlineManager.setOnline(true));
    await settle();
    expect(result.current).toBe('online');
  });
});
