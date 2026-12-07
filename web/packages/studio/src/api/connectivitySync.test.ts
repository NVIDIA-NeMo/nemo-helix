// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  NETWORK_FAILURE_THRESHOLD,
  reportNetworkFailure,
  reportServerResponse,
  resetConnectivityState,
} from '@nemo/sdk/src/utils/connectivity';
import {
  CONNECTIVITY_PROBE_INTERVAL_MS,
  startConnectivitySync,
} from '@studio/api/connectivitySync';
import { checkPlatformHealth } from '@studio/api/platformHealth';
import { onlineManager, QueryClient } from '@tanstack/react-query';

vi.mock('@studio/api/platformHealth', () => ({
  checkPlatformHealth: vi.fn(),
}));

const mockCheckPlatformHealth = vi.mocked(checkPlatformHealth);

const failRequests = (count: number): void => {
  for (let attempt = 0; attempt < count; attempt += 1) reportNetworkFailure();
};

describe('startConnectivitySync', () => {
  let client: QueryClient;
  let stop: () => void;

  beforeEach(() => {
    resetConnectivityState();
    mockCheckPlatformHealth.mockReset();
    mockCheckPlatformHealth.mockResolvedValue('unreachable');
    client = new QueryClient();
    stop = startConnectivitySync(client);
  });

  afterEach(() => {
    stop();
    vi.useRealTimers();
  });

  it('keeps queries running after a single network failure', () => {
    failRequests(1);

    expect(onlineManager.isOnline()).toBe(true);
    expect(mockCheckPlatformHealth).not.toHaveBeenCalled();
  });

  it('does not pause queries when the platform answers the confirmation check', async () => {
    mockCheckPlatformHealth.mockResolvedValue('live');

    failRequests(NETWORK_FAILURE_THRESHOLD);

    await vi.waitFor(() => expect(mockCheckPlatformHealth).toHaveBeenCalledOnce());
    expect(onlineManager.isOnline()).toBe(true);
  });

  it('pauses queries while the server is unreachable and resumes them after a response', async () => {
    failRequests(NETWORK_FAILURE_THRESHOLD);
    await vi.waitFor(() => expect(onlineManager.isOnline()).toBe(false));

    reportServerResponse();

    expect(onlineManager.isOnline()).toBe(true);
  });

  it('pauses queries while the browser is offline', () => {
    window.dispatchEvent(new Event('offline'));
    expect(onlineManager.isOnline()).toBe(false);

    window.dispatchEvent(new Event('online'));
    expect(onlineManager.isOnline()).toBe(true);
  });

  it('refreshes stale data once the connection is back', async () => {
    const invalidateQueries = vi.spyOn(client, 'invalidateQueries');
    failRequests(NETWORK_FAILURE_THRESHOLD);
    await vi.waitFor(() => expect(onlineManager.isOnline()).toBe(false));
    expect(invalidateQueries).not.toHaveBeenCalled();

    reportServerResponse();

    expect(invalidateQueries).toHaveBeenCalledOnce();
    expect(invalidateQueries).toHaveBeenCalledWith(undefined, { cancelRefetch: false });
  });

  it('probes the platform while unreachable and stops once it answers', async () => {
    vi.useFakeTimers();
    mockCheckPlatformHealth
      .mockResolvedValueOnce('unreachable') // confirmation check
      .mockResolvedValueOnce('unreachable') // first probe
      .mockResolvedValue('live'); // second probe
    failRequests(NETWORK_FAILURE_THRESHOLD);
    await vi.waitFor(() => expect(onlineManager.isOnline()).toBe(false));

    await vi.advanceTimersByTimeAsync(CONNECTIVITY_PROBE_INTERVAL_MS);
    await vi.waitFor(() => expect(mockCheckPlatformHealth).toHaveBeenCalledTimes(2));
    expect(onlineManager.isOnline()).toBe(false);

    await vi.advanceTimersByTimeAsync(CONNECTIVITY_PROBE_INTERVAL_MS);
    await vi.waitFor(() => expect(onlineManager.isOnline()).toBe(true));
    expect(mockCheckPlatformHealth).toHaveBeenCalledTimes(3);

    await vi.advanceTimersByTimeAsync(CONNECTIVITY_PROBE_INTERVAL_MS * 2);
    expect(mockCheckPlatformHealth).toHaveBeenCalledTimes(3);
  });
});
