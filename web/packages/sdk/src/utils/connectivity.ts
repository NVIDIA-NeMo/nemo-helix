// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AxiosInstance, AxiosResponse } from 'axios';

/*
 * Tracks whether the browser can reach the platform from two signals: the browser's
 * `online`/`offline` events, and the outcome of every request sent through the shared
 * request layer (`platformFetch` and the generated axios fetchers).
 *
 * Only a request that no platform answered counts as a network failure. Any HTTP response
 * the platform produced (including 401, 404 and its own JSON 5xx errors) shows that the
 * server is reachable and starts the count over.
 */

/** `offline`: the browser has no network. `unreachable`: it has one, but the platform isn't answering. */
export type ConnectivityStatus = 'online' | 'offline' | 'unreachable';

/** Asks the platform directly whether it is up. Resolves `true` when it answered. */
export type ReachabilityCheck = () => Promise<boolean>;

/**
 * Consecutive network failures, with no successful response in between, before the platform is
 * suspected to be unreachable. A single failed request is noise: a flaky hop, or a request cut
 * off by navigation.
 */
export const NETWORK_FAILURE_THRESHOLD = 3;

// Error pages from an ingress, load balancer or the Vite dev proxy in front of the platform.
// The platform's own handlers answer with JSON, so a JSON body means the platform did answer.
const GATEWAY_FAILURE_STATUSES: ReadonlySet<number> = new Set([500, 502, 503, 504]);

const AXIOS_CANCELED_CODE = 'ERR_CANCELED';

type ConnectivityListener = () => void;

const listeners = new Set<ConnectivityListener>();
const trackedAxiosInstances = new WeakSet<object>();

const readBrowserOnline = (): boolean =>
  typeof navigator === 'undefined' || typeof navigator.onLine !== 'boolean' || navigator.onLine;

let browserOnline = readBrowserOnline();
let consecutiveFailures = 0;
let serverConfirmedDown = false;
let reachabilityCheck: ReachabilityCheck | undefined;
let isCheckingReachability = false;

const computeStatus = (): ConnectivityStatus => {
  if (!browserOnline) return 'offline';
  if (consecutiveFailures < NETWORK_FAILURE_THRESHOLD) return 'online';
  // With a reachability check registered, failures alone only raise suspicion. The check decides.
  return reachabilityCheck === undefined || serverConfirmedDown ? 'unreachable' : 'online';
};

let status: ConnectivityStatus = computeStatus();

const update = (): void => {
  const next = computeStatus();
  if (next === status) return;
  status = next;
  listeners.forEach((listener) => listener());
};

const confirmUnreachable = (): void => {
  const check = reachabilityCheck;
  if (!check || serverConfirmedDown || isCheckingReachability) return;

  isCheckingReachability = true;
  void check()
    .catch(() => false)
    .then((reachable) => {
      isCheckingReachability = false;
      if (reachable) {
        consecutiveFailures = 0;
      } else if (consecutiveFailures >= NETWORK_FAILURE_THRESHOLD) {
        // Only if no request succeeded while the check was running.
        serverConfirmedDown = true;
      }
      update();
    });
};

const handleOnline = (): void => {
  browserOnline = true;
  // Failures seen while offline say nothing about the server, so start counting afresh.
  consecutiveFailures = 0;
  serverConfirmedDown = false;
  update();
};

const handleOffline = (): void => {
  browserOnline = false;
  update();
};

const hasWindowEvents = (): boolean =>
  typeof window !== 'undefined' && typeof window.addEventListener === 'function';

const attachBrowserListeners = (): void => {
  if (!hasWindowEvents()) return;
  window.addEventListener('online', handleOnline);
  window.addEventListener('offline', handleOffline);
  // Catch up on any change that happened while nothing was listening.
  browserOnline = readBrowserOnline();
  status = computeStatus();
};

const detachBrowserListeners = (): void => {
  if (!hasWindowEvents()) return;
  window.removeEventListener('online', handleOnline);
  window.removeEventListener('offline', handleOffline);
};

/** Current status. Stable between changes, so it is safe as a `useSyncExternalStore` snapshot. */
export const getConnectivityStatus = (): ConnectivityStatus => {
  if (listeners.size === 0) {
    // Nothing is listening for browser events, so read the browser's state directly.
    browserOnline = readBrowserOnline();
    status = computeStatus();
  }
  return status;
};

/** Calls `listener` whenever the status changes. Returns the unsubscribe function. */
export const subscribeConnectivity = (listener: ConnectivityListener): (() => void) => {
  if (listeners.size === 0) attachBrowserListeners();
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0) detachBrowserListeners();
  };
};

/** Records a request that got no answer from the platform. */
export const reportNetworkFailure = (): void => {
  consecutiveFailures += 1;
  if (consecutiveFailures >= NETWORK_FAILURE_THRESHOLD) confirmUnreachable();
  update();
};

/** Records any answer from the platform, which proves it is reachable. */
export const reportServerResponse = (): void => {
  if (consecutiveFailures === 0 && !serverConfirmedDown) return;
  consecutiveFailures = 0;
  serverConfirmedDown = false;
  update();
};

/**
 * Registers a direct check of the platform that must also fail before the tracker reports
 * `unreachable`. Without one, reaching the threshold is enough. Returns a function that
 * unregisters it.
 */
export const setReachabilityCheck = (check: ReachabilityCheck): (() => void) => {
  reachabilityCheck = check;
  update();
  return () => {
    if (reachabilityCheck !== check) return;
    reachabilityCheck = undefined;
    update();
  };
};

const isJsonContentType = (contentType: string | null | undefined): boolean =>
  typeof contentType === 'string' && /\bjson\b/i.test(contentType);

/** Whether a response is a proxy's error page rather than an answer from the platform. */
export const isGatewayFailureResponse = (
  status: number,
  contentType: string | null | undefined
): boolean => GATEWAY_FAILURE_STATUSES.has(status) && !isJsonContentType(contentType);

/** Records the outcome of a request that received an HTTP response. */
export const recordResponse = (status: number, contentType: string | null | undefined): void => {
  if (isGatewayFailureResponse(status, contentType)) {
    reportNetworkFailure();
    return;
  }
  reportServerResponse();
};

interface AxiosLikeError {
  isAxiosError: true;
  code?: string;
  response?: { status: number; headers?: unknown };
}

const isAxiosLikeError = (error: unknown): error is AxiosLikeError =>
  typeof error === 'object' &&
  error !== null &&
  'isAxiosError' in error &&
  error.isAxiosError === true;

const hasErrorName = (error: unknown, name: string): boolean =>
  typeof error === 'object' && error !== null && 'name' in error && error.name === name;

const readContentType = (headers: unknown): string | undefined => {
  if (typeof headers !== 'object' || headers === null) return undefined;
  // axios normalizes response header names to lower case.
  const value: unknown = Reflect.get(headers, 'content-type');
  return typeof value === 'string' ? value : undefined;
};

/** Records a failed request. Cancellations and unrelated errors are ignored. */
export const recordRequestError = (error: unknown): void => {
  if (isAxiosLikeError(error)) {
    if (error.code === AXIOS_CANCELED_CODE) return;
    if (error.response) {
      recordResponse(error.response.status, readContentType(error.response.headers));
      return;
    }
    reportNetworkFailure();
    return;
  }
  if (hasErrorName(error, 'AbortError')) return;
  if (error instanceof TypeError || hasErrorName(error, 'TimeoutError')) reportNetworkFailure();
};

/** `fetch` that records its outcome. Resolves and rejects exactly like `fetch`. */
export const fetchWithConnectivityTracking = async (
  input: RequestInfo | URL,
  init?: RequestInit
): Promise<Response> => {
  let response: Response;
  try {
    response = await fetch(input, init);
  } catch (error) {
    recordRequestError(error);
    throw error;
  }
  recordResponse(response.status, response.headers.get('content-type'));
  return response;
};

/** Records the outcome of every request sent through `instance`. Installs once per instance. */
export const installAxiosConnectivityTracking = (
  instance: Pick<AxiosInstance, 'interceptors'>
): void => {
  if (trackedAxiosInstances.has(instance)) return;
  trackedAxiosInstances.add(instance);
  instance.interceptors.response.use(
    (response: AxiosResponse) => {
      recordResponse(response.status, readContentType(response.headers));
      return response;
    },
    (error: unknown) => {
      recordRequestError(error);
      return Promise.reject(error);
    }
  );
};

/** Test-only: returns the tracker to its initial state. Subscribers stay subscribed. */
export const resetConnectivityState = (): void => {
  consecutiveFailures = 0;
  serverConfirmedDown = false;
  reachabilityCheck = undefined;
  isCheckingReachability = false;
  browserOnline = readBrowserOnline();
  status = computeStatus();
};
