// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  lazyRoute,
  PRELOAD_RETRY_BASE_MS,
  PRELOAD_RETRY_MAX_MS,
  preloadRetryDelay,
  waitForRouteLoads,
} from '@studio/routes/lazyRoute';
import { act, render, screen } from '@testing-library/react';
import { type ElementType, type FC, Suspense } from 'react';

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason: unknown) => void;
}

const deferred = <T,>(): Deferred<T> => {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

const Page: FC = () => <div>Page content</div>;

// The lazy page settles in a microtask after render returns; `findBy*` waits for it inside act.
const renderLazy = (Lazy: ElementType) =>
  render(
    <Suspense fallback={<div>Loading</div>}>
      <Lazy />
    </Suspense>
  );

/** Lets pending promise callbacks run. */
const flush = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

describe('lazyRoute', () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('imports the page once however often it is preloaded', async () => {
    const load = vi.fn(() => Promise.resolve({ default: Page }));
    const Lazy = lazyRoute(load);

    await Promise.all([Lazy.preload(), Lazy.preload(), Lazy.preload()]);

    expect(load).toHaveBeenCalledTimes(1);
  });

  it('renders a preloaded page from the same import the preload started', async () => {
    const load = vi.fn(() => Promise.resolve({ default: Page }));
    const Lazy = lazyRoute(load);
    await Lazy.preload();

    renderLazy(Lazy);

    expect(await screen.findByText('Page content')).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(1);
  });

  it('renders a preloaded page without showing the loading fallback', async () => {
    const Lazy = lazyRoute(() => Promise.resolve({ default: Page }));
    await Lazy.preload();

    renderLazy(Lazy);

    // Synchronous: a preloaded page must not suspend, or the router's boundary flashes its fallback.
    expect(screen.getByText('Page content')).toBeInTheDocument();
    expect(screen.queryByText('Loading')).not.toBeInTheDocument();
  });

  it('keeps a page that mounted while loading mounted once its code arrives', async () => {
    const module = deferred<{ default: FC }>();
    const Lazy = lazyRoute(() => module.promise);
    const { rerender } = renderLazy(Lazy);
    expect(screen.getByText('Loading')).toBeInTheDocument();

    await act(async () => module.resolve({ default: Page }));
    const page = await screen.findByText('Page content');
    rerender(
      <Suspense fallback={<div>Loading</div>}>
        <Lazy />
      </Suspense>
    );

    expect(screen.getByText('Page content')).toBe(page);
  });

  it('lets a preload join an import the router already started', async () => {
    const module = deferred<{ default: FC }>();
    const load = vi.fn(() => module.promise);
    const Lazy = lazyRoute(load);

    renderLazy(Lazy);
    const preloaded = Lazy.preload();
    await act(async () => module.resolve({ default: Page }));

    await expect(preloaded).resolves.toBeUndefined();
    expect(await screen.findByText('Page content')).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(1);
  });

  it('swallows a failed preload and lets the router retry the import at once', async () => {
    vi.spyOn(console, 'debug').mockImplementation(() => {});
    const load = vi
      .fn<() => Promise<{ default: FC }>>()
      .mockRejectedValueOnce(new Error('chunk failed'))
      .mockResolvedValue({ default: Page });
    const Lazy = lazyRoute(load);

    await expect(Lazy.preload()).resolves.toBeUndefined();
    renderLazy(Lazy);

    expect(await screen.findByText('Page content')).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(2);
  });

  describe('preload backoff after a failed import', () => {
    // Only Date is faked: React and Testing Library keep their real timers.
    beforeEach(() => {
      vi.useFakeTimers({ toFake: ['Date'] });
      vi.spyOn(console, 'debug').mockImplementation(() => {});
    });

    const failingLoad = () =>
      vi.fn<() => Promise<{ default: FC }>>().mockRejectedValue(new Error('chunk failed'));

    it('doubles the wait after each failure, up to the cap', () => {
      expect([1, 2, 3, 4].map(preloadRetryDelay)).toEqual([
        PRELOAD_RETRY_BASE_MS,
        2 * PRELOAD_RETRY_BASE_MS,
        4 * PRELOAD_RETRY_BASE_MS,
        8 * PRELOAD_RETRY_BASE_MS,
      ]);
      expect(preloadRetryDelay(20)).toBe(PRELOAD_RETRY_MAX_MS);
    });

    it('skips preloads until the wait has passed, then tries again', async () => {
      const load = failingLoad();
      const Lazy = lazyRoute(load);

      await Lazy.preload();
      vi.advanceTimersByTime(PRELOAD_RETRY_BASE_MS - 1);
      await Lazy.preload();
      expect(load).toHaveBeenCalledTimes(1);

      vi.advanceTimersByTime(1);
      await Lazy.preload();
      expect(load).toHaveBeenCalledTimes(2);
    });

    it('waits longer after each consecutive failure', async () => {
      const load = failingLoad();
      const Lazy = lazyRoute(load);

      await Lazy.preload();
      vi.advanceTimersByTime(PRELOAD_RETRY_BASE_MS);
      await Lazy.preload();
      vi.advanceTimersByTime(PRELOAD_RETRY_BASE_MS);
      await Lazy.preload();
      expect(load).toHaveBeenCalledTimes(2);

      vi.advanceTimersByTime(PRELOAD_RETRY_BASE_MS);
      await Lazy.preload();
      expect(load).toHaveBeenCalledTimes(3);
    });

    it('starts over after the page loads', async () => {
      const load = vi
        .fn<() => Promise<{ default: FC }>>()
        .mockRejectedValueOnce(new Error('chunk failed'))
        .mockRejectedValueOnce(new Error('chunk failed'))
        .mockResolvedValueOnce({ default: Page });
      const Lazy = lazyRoute(load);

      await Lazy.preload();
      vi.advanceTimersByTime(PRELOAD_RETRY_BASE_MS);
      await Lazy.preload();
      vi.advanceTimersByTime(2 * PRELOAD_RETRY_BASE_MS);
      await Lazy.preload();
      expect(load).toHaveBeenCalledTimes(3);

      // Loaded: further preloads reuse the module instead of importing again.
      await Lazy.preload();
      expect(load).toHaveBeenCalledTimes(3);
    });

    it('lets the router render the page while preloads are backing off', async () => {
      const load = vi
        .fn<() => Promise<{ default: FC }>>()
        .mockRejectedValueOnce(new Error('chunk failed'))
        .mockResolvedValue({ default: Page });
      const Lazy = lazyRoute(load);
      await Lazy.preload();

      await Lazy.preload();
      expect(load).toHaveBeenCalledTimes(1);
      renderLazy(Lazy);

      expect(await screen.findByText('Page content')).toBeInTheDocument();
      expect(load).toHaveBeenCalledTimes(2);
    });

    it('lets a preload join a render already retrying the import', async () => {
      const retry = deferred<{ default: FC }>();
      const load = vi
        .fn<() => Promise<{ default: FC }>>()
        .mockRejectedValueOnce(new Error('chunk failed'))
        .mockReturnValueOnce(retry.promise);
      const Lazy = lazyRoute(load);
      await Lazy.preload();

      renderLazy(Lazy);
      const preloaded = Lazy.preload();
      await act(async () => retry.resolve({ default: Page }));

      await expect(preloaded).resolves.toBeUndefined();
      expect(await screen.findByText('Page content')).toBeInTheDocument();
      expect(load).toHaveBeenCalledTimes(2);
    });
  });
});

describe('waitForRouteLoads', () => {
  it('waits for a page the router is rendering', async () => {
    const module = deferred<{ default: FC }>();
    const Lazy = lazyRoute(() => module.promise);
    renderLazy(Lazy);

    let settled = false;
    void waitForRouteLoads().then(() => {
      settled = true;
    });
    await flush();
    expect(settled).toBe(false);

    await act(async () => module.resolve({ default: Page }));
    await screen.findByText('Page content');
    expect(settled).toBe(true);
  });

  it('does not wait for a prefetch', async () => {
    const module = deferred<{ default: FC }>();
    const Lazy = lazyRoute(() => module.promise);

    const preloaded = Lazy.preload();

    await expect(waitForRouteLoads()).resolves.toBeUndefined();
    module.resolve({ default: Page });
    await preloaded;
  });
});
