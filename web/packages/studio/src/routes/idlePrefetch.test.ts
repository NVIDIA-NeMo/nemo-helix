// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  browserIdlePrefetchEnvironment,
  IDLE_FALLBACK_DELAY_MS,
  type IdlePrefetchEnvironment,
  startIdlePrefetch,
} from '@studio/routes/idlePrefetch';

interface Deferred {
  promise: Promise<void>;
  resolve: () => void;
}

const deferred = (): Deferred => {
  let resolve!: () => void;
  const promise = new Promise<void>((res) => {
    resolve = res;
  });
  return { promise, resolve };
};

/** Lets every pending promise callback run. */
const flush = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

/** An environment whose idle periods only happen when the test says so. */
const fakeEnvironment = (overrides: Partial<IdlePrefetchEnvironment> = {}) => {
  const idleCallbacks: (() => void)[] = [];
  const env: IdlePrefetchEnvironment = {
    whenPageLoaded: () => Promise.resolve(),
    whenRouteLoadsSettle: () => Promise.resolve(),
    onIdle: (callback) => {
      idleCallbacks.push(callback);
      return () => {
        idleCallbacks.splice(idleCallbacks.indexOf(callback), 1);
      };
    },
    saveData: () => false,
    ...overrides,
  };
  const goIdle = async () => {
    await flush();
    idleCallbacks.shift()?.();
    await flush();
  };
  return { env, goIdle, idleRequests: () => idleCallbacks.length };
};

describe('startIdlePrefetch', () => {
  it('loads pages in order, one per idle period, never two at once', async () => {
    const first = deferred();
    const prefetchFirst = vi.fn(() => first.promise);
    const prefetchSecond = vi.fn(() => Promise.resolve());
    const { env, goIdle, idleRequests } = fakeEnvironment();

    startIdlePrefetch([prefetchFirst, prefetchSecond], env);
    await flush();
    expect(prefetchFirst).not.toHaveBeenCalled();

    await goIdle();
    expect(prefetchFirst).toHaveBeenCalledTimes(1);
    // The second page waits for the first to finish, not just for the next idle period.
    expect(idleRequests()).toBe(0);

    first.resolve();
    await goIdle();
    expect(prefetchSecond).toHaveBeenCalledTimes(1);
  });

  it('starts only after the document has loaded', async () => {
    const pageLoaded = deferred();
    const { env, idleRequests } = fakeEnvironment({ whenPageLoaded: () => pageLoaded.promise });

    startIdlePrefetch([vi.fn(() => Promise.resolve())], env);
    await flush();
    expect(idleRequests()).toBe(0);

    pageLoaded.resolve();
    await flush();
    expect(idleRequests()).toBe(1);
  });

  it('waits while the router is still loading the page being opened', async () => {
    const routeLoads = deferred();
    const prefetch = vi.fn(() => Promise.resolve());
    const { env, goIdle, idleRequests } = fakeEnvironment({
      whenRouteLoadsSettle: () => routeLoads.promise,
    });

    startIdlePrefetch([prefetch], env);
    await goIdle();
    expect(idleRequests()).toBe(0);
    expect(prefetch).not.toHaveBeenCalled();

    routeLoads.resolve();
    await goIdle();
    expect(prefetch).toHaveBeenCalledTimes(1);
  });

  it('does nothing when the user has asked to save data', async () => {
    const prefetch = vi.fn(() => Promise.resolve());
    const { env, goIdle, idleRequests } = fakeEnvironment({ saveData: () => true });

    startIdlePrefetch([prefetch], env);
    await goIdle();

    expect(idleRequests()).toBe(0);
    expect(prefetch).not.toHaveBeenCalled();
  });

  it('stops, cancelling the pending idle callback, when cancelled', async () => {
    const prefetch = vi.fn(() => Promise.resolve());
    const { env, goIdle, idleRequests } = fakeEnvironment();

    const cancel = startIdlePrefetch([prefetch], env);
    await flush();
    expect(idleRequests()).toBe(1);

    cancel();
    await goIdle();

    expect(idleRequests()).toBe(0);
    expect(prefetch).not.toHaveBeenCalled();
  });

  it('keeps going after a prefetch that rejects despite its contract', async () => {
    const failing = vi.fn(() => Promise.reject(new Error('chunk failed')));
    const next = vi.fn(() => Promise.resolve());
    const { env, goIdle } = fakeEnvironment();

    startIdlePrefetch([failing, next], env);
    await goIdle();
    await goIdle();

    expect(next).toHaveBeenCalledTimes(1);
  });
});

describe('browserIdlePrefetchEnvironment', () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    Reflect.deleteProperty(navigator, 'connection');
  });

  it('reads the Save-Data preference from navigator.connection', () => {
    expect(browserIdlePrefetchEnvironment.saveData()).toBe(false);

    Object.defineProperty(navigator, 'connection', {
      value: { saveData: true },
      configurable: true,
    });

    expect(browserIdlePrefetchEnvironment.saveData()).toBe(true);
  });

  it('uses requestIdleCallback when the browser has it', () => {
    const requestIdleCallback = vi.fn(() => 7);
    const cancelIdleCallback = vi.fn();
    vi.stubGlobal('requestIdleCallback', requestIdleCallback);
    vi.stubGlobal('cancelIdleCallback', cancelIdleCallback);

    const cancel = browserIdlePrefetchEnvironment.onIdle(() => {});
    cancel();

    expect(requestIdleCallback).toHaveBeenCalledTimes(1);
    expect(cancelIdleCallback).toHaveBeenCalledWith(7);
  });

  it('falls back to a delay when the browser has no requestIdleCallback', () => {
    vi.useFakeTimers();
    vi.stubGlobal('requestIdleCallback', undefined);
    const callback = vi.fn();

    browserIdlePrefetchEnvironment.onIdle(callback);
    vi.advanceTimersByTime(IDLE_FALLBACK_DELAY_MS - 1);
    expect(callback).not.toHaveBeenCalled();

    vi.advanceTimersByTime(1);
    expect(callback).toHaveBeenCalledTimes(1);
  });
});
