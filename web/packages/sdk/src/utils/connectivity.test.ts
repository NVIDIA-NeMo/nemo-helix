// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import axios, { AxiosError } from 'axios';

import {
  fetchWithConnectivityTracking,
  getConnectivityStatus,
  installAxiosConnectivityTracking,
  isGatewayFailureResponse,
  NETWORK_FAILURE_THRESHOLD,
  recordRequestError,
  reportNetworkFailure,
  reportServerResponse,
  resetConnectivityState,
  setReachabilityCheck,
  subscribeConnectivity,
} from './connectivity';

const failTimes = (count: number): void => {
  for (let attempt = 0; attempt < count; attempt += 1) reportNetworkFailure();
};

const flushPromises = (): Promise<void> =>
  new Promise((resolve) => {
    setTimeout(resolve, 0);
  });

const axiosError = (code: string, response?: { status: number; contentType: string }) => ({
  isAxiosError: true,
  message: 'Request failed',
  code,
  response: response && {
    status: response.status,
    headers: { 'content-type': response.contentType },
  },
});

const stubBrowser = (onLine: boolean): EventTarget => {
  const browser = new EventTarget();
  vi.stubGlobal('window', browser);
  vi.stubGlobal('navigator', { onLine });
  return browser;
};

describe('connectivity tracker', () => {
  const cleanups: Array<() => void> = [];

  beforeEach(() => {
    resetConnectivityState();
  });

  afterEach(() => {
    cleanups.splice(0).forEach((cleanup) => cleanup());
    vi.unstubAllGlobals();
    resetConnectivityState();
  });

  describe('network failures', () => {
    it('stays online after a single failed request', () => {
      reportNetworkFailure();

      expect(getConnectivityStatus()).toBe('online');
    });

    it('reports the server unreachable after consecutive failures and notifies once', () => {
      const listener = vi.fn();
      cleanups.push(subscribeConnectivity(listener));

      failTimes(NETWORK_FAILURE_THRESHOLD + 2);

      expect(getConnectivityStatus()).toBe('unreachable');
      expect(listener).toHaveBeenCalledOnce();
    });

    it('starts counting again after any server response', () => {
      failTimes(NETWORK_FAILURE_THRESHOLD - 1);
      reportServerResponse();
      failTimes(NETWORK_FAILURE_THRESHOLD - 1);

      expect(getConnectivityStatus()).toBe('online');
    });

    it('recovers once a request succeeds', () => {
      failTimes(NETWORK_FAILURE_THRESHOLD);
      reportServerResponse();

      expect(getConnectivityStatus()).toBe('online');
    });
  });

  describe('classifying failures', () => {
    it.each([
      [502, 'text/html'],
      [503, 'text/html; charset=utf-8'],
      [504, undefined],
      [500, 'text/plain'],
    ])('treats a %i %s response as a gateway failure', (status, contentType) => {
      expect(isGatewayFailureResponse(status, contentType)).toBe(true);
    });

    it.each([
      [502, 'application/json'],
      [503, 'application/problem+json'],
      [401, 'text/html'],
      [404, 'application/json'],
      [200, 'text/html'],
    ])('treats a %i %s response as the platform answering', (status, contentType) => {
      expect(isGatewayFailureResponse(status, contentType)).toBe(false);
    });

    it('counts transport errors and ignores cancellations', () => {
      recordRequestError(new DOMException('The user aborted a request.', 'AbortError'));
      recordRequestError(axiosError('ERR_CANCELED'));
      recordRequestError(new Error('Something else went wrong'));
      expect(getConnectivityStatus()).toBe('online');

      recordRequestError(new TypeError('Failed to fetch'));
      recordRequestError(axiosError('ERR_NETWORK'));
      recordRequestError(new DOMException('The operation timed out.', 'TimeoutError'));
      expect(getConnectivityStatus()).toBe('unreachable');
    });

    it('treats an axios error with a platform response as the server answering', () => {
      failTimes(NETWORK_FAILURE_THRESHOLD - 1);
      recordRequestError(
        axiosError('ERR_BAD_REQUEST', { status: 404, contentType: 'application/json' })
      );
      failTimes(NETWORK_FAILURE_THRESHOLD - 1);

      expect(getConnectivityStatus()).toBe('online');
    });

    it('counts an axios gateway error page as a failure', () => {
      failTimes(NETWORK_FAILURE_THRESHOLD - 1);
      recordRequestError(axiosError('ERR_BAD_RESPONSE', { status: 502, contentType: 'text/html' }));

      expect(getConnectivityStatus()).toBe('unreachable');
    });
  });

  describe('fetchWithConnectivityTracking', () => {
    it('counts rejected fetches and rethrows the original error', async () => {
      const error = new TypeError('Failed to fetch');
      vi.stubGlobal('fetch', vi.fn().mockRejectedValue(error));

      for (let attempt = 0; attempt < NETWORK_FAILURE_THRESHOLD; attempt += 1) {
        await expect(
          fetchWithConnectivityTracking('https://platform.example.test/apis')
        ).rejects.toBe(error);
      }

      expect(getConnectivityStatus()).toBe('unreachable');
    });

    it('counts a gateway error page as a failure and still returns it', async () => {
      vi.stubGlobal(
        'fetch',
        vi.fn().mockResolvedValue(
          new Response('<html>Bad Gateway</html>', {
            status: 502,
            headers: { 'Content-Type': 'text/html' },
          })
        )
      );
      failTimes(NETWORK_FAILURE_THRESHOLD - 1);

      const response = await fetchWithConnectivityTracking('https://platform.example.test/apis');

      expect(response.status).toBe(502);
      expect(getConnectivityStatus()).toBe('unreachable');
    });

    it('treats a platform error response as the server answering', async () => {
      vi.stubGlobal(
        'fetch',
        vi.fn().mockResolvedValue(Response.json({ detail: 'Not found' }, { status: 404 }))
      );
      failTimes(NETWORK_FAILURE_THRESHOLD);

      await fetchWithConnectivityTracking('https://platform.example.test/apis');

      expect(getConnectivityStatus()).toBe('online');
    });
  });

  describe('installAxiosConnectivityTracking', () => {
    it('counts each failed axios request once, however often it is installed', async () => {
      const instance = axios.create({
        adapter: () => Promise.reject(new AxiosError('Network Error', AxiosError.ERR_NETWORK)),
      });
      installAxiosConnectivityTracking(instance);
      installAxiosConnectivityTracking(instance);
      failTimes(NETWORK_FAILURE_THRESHOLD - 2);

      await expect(instance.get('/apis/example')).rejects.toThrow('Network Error');
      expect(getConnectivityStatus()).toBe('online');

      await expect(instance.get('/apis/example')).rejects.toThrow('Network Error');
      expect(getConnectivityStatus()).toBe('unreachable');
    });

    it('treats any axios response as the server answering', async () => {
      const instance = axios.create({
        adapter: async (config) => ({
          data: {},
          status: 200,
          statusText: 'OK',
          headers: {},
          config,
        }),
      });
      installAxiosConnectivityTracking(instance);
      failTimes(NETWORK_FAILURE_THRESHOLD);

      await instance.get('/apis/example');

      expect(getConnectivityStatus()).toBe('online');
    });
  });

  describe('browser events', () => {
    it('reports offline and online from browser events', () => {
      const browser = stubBrowser(true);
      const listener = vi.fn();
      cleanups.push(subscribeConnectivity(listener));

      browser.dispatchEvent(new Event('offline'));
      expect(getConnectivityStatus()).toBe('offline');

      browser.dispatchEvent(new Event('online'));
      expect(getConnectivityStatus()).toBe('online');
      expect(listener).toHaveBeenCalledTimes(2);
    });

    it('starts offline when the browser already is', () => {
      stubBrowser(false);

      expect(getConnectivityStatus()).toBe('offline');
    });

    it('forgets failures seen while offline once the browser is back online', () => {
      const browser = stubBrowser(true);
      cleanups.push(subscribeConnectivity(() => undefined));

      browser.dispatchEvent(new Event('offline'));
      failTimes(NETWORK_FAILURE_THRESHOLD);
      browser.dispatchEvent(new Event('online'));

      expect(getConnectivityStatus()).toBe('online');
    });
  });

  describe('reachability check', () => {
    it('stays online and starts counting again when the platform answers the check', async () => {
      const check = vi.fn<() => Promise<boolean>>().mockResolvedValue(true);
      cleanups.push(setReachabilityCheck(check));

      failTimes(NETWORK_FAILURE_THRESHOLD);
      await flushPromises();

      expect(check).toHaveBeenCalledOnce();
      expect(getConnectivityStatus()).toBe('online');

      failTimes(NETWORK_FAILURE_THRESHOLD - 1);
      expect(check).toHaveBeenCalledOnce();
    });

    it('reports unreachable only after the check fails', async () => {
      cleanups.push(setReachabilityCheck(() => Promise.resolve(false)));

      failTimes(NETWORK_FAILURE_THRESHOLD);
      expect(getConnectivityStatus()).toBe('online');

      await flushPromises();
      expect(getConnectivityStatus()).toBe('unreachable');

      reportServerResponse();
      expect(getConnectivityStatus()).toBe('online');
    });

    it('treats a check that throws as unreachable', async () => {
      cleanups.push(setReachabilityCheck(() => Promise.reject(new Error('probe failed'))));

      failTimes(NETWORK_FAILURE_THRESHOLD);
      await flushPromises();

      expect(getConnectivityStatus()).toBe('unreachable');
    });
  });
});
