// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  STALE_BUILD_RELOAD_COOLDOWN_MS,
  STALE_BUILD_RELOAD_KEY,
  reloadOnStaleChunk,
} from '@studio/util/staleBuild';

describe('reloadOnStaleChunk', () => {
  const reload = vi.fn();
  const originalLocation = window.location;
  const preloadError = () => new Event('vite:preloadError', { cancelable: true });

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-08T12:00:00Z'));
    window.sessionStorage.clear();
    reload.mockReset();
    Object.defineProperty(window, 'location', { value: { reload }, writable: true });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    Object.defineProperty(window, 'location', { value: originalLocation, writable: true });
  });

  it('reloads and swallows the error on the first stale chunk', () => {
    const event = preloadError();
    reloadOnStaleChunk(event);
    expect(event.defaultPrevented).toBe(true);
    expect(reload).toHaveBeenCalledOnce();
    expect(window.sessionStorage.getItem(STALE_BUILD_RELOAD_KEY)).toBe(String(Date.now()));
  });

  it('lets the error through when it recurs right after a reload', () => {
    reloadOnStaleChunk(preloadError());
    vi.advanceTimersByTime(STALE_BUILD_RELOAD_COOLDOWN_MS - 1);
    const event = preloadError();
    reloadOnStaleChunk(event);
    expect(event.defaultPrevented).toBe(false);
    expect(reload).toHaveBeenCalledOnce();
  });

  it('reloads again once the cooldown has passed', () => {
    reloadOnStaleChunk(preloadError());
    vi.advanceTimersByTime(STALE_BUILD_RELOAD_COOLDOWN_MS);
    reloadOnStaleChunk(preloadError());
    expect(reload).toHaveBeenCalledTimes(2);
  });

  it.each(['getItem', 'setItem'] as const)(
    'lets the error through when sessionStorage.%s throws',
    (method) => {
      vi.spyOn(window.sessionStorage, method).mockImplementation(() => {
        throw new Error('denied');
      });
      const event = preloadError();
      reloadOnStaleChunk(event);
      expect(event.defaultPrevented).toBe(false);
      expect(reload).not.toHaveBeenCalled();
    }
  );
});
