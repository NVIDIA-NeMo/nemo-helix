// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { browserPage } from '@nemo/common/src/utils/browserPage';
import {
  CHUNK_RELOAD_GUARD_KEY,
  CHUNK_RELOAD_GUARD_MS,
  importPluginBundle,
  PLUGIN_IMPORT_WINDOW_MS,
  installChunkLoadRecovery,
  isChunkLoadError,
  isChunkReloadInProgress,
  reloadForChunkLoadError,
  resetChunkLoadRecovery,
} from '@nemo/common/src/utils/chunkLoadRecovery';

const NOW = 1_800_000_000_000;
const chunkError = () =>
  new TypeError(
    'Failed to fetch dynamically imported module: http://localhost/studio/assets/Page-abc.js'
  );
const preloadError = (payload: Error) =>
  Object.assign(new Event('vite:preloadError', { cancelable: true }), { payload });
const mockReload = () => vi.spyOn(browserPage, 'reload').mockImplementation(() => {});
// What Vite's build makes of `import(url)`: a failure is announced as vite:preloadError first,
// then rethrown unless a listener called preventDefault.
const viteWrappedImport = (error: Error) => () =>
  Promise.reject(error).catch((reason: unknown) => {
    const event = preloadError(reason as Error);
    window.dispatchEvent(event);
    if (!event.defaultPrevented) {
      throw reason;
    }
  });

beforeEach(() => {
  resetChunkLoadRecovery();
  window.sessionStorage.removeItem(CHUNK_RELOAD_GUARD_KEY);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('isChunkLoadError', () => {
  it.each([
    'Failed to fetch dynamically imported module: https://x/assets/a.js',
    'error loading dynamically imported module: https://x/assets/a.js',
    'Importing a module script failed.',
    'Unable to preload CSS for /studio/assets/a.css',
  ])('recognizes %s', (message) => {
    expect(isChunkLoadError(new TypeError(message))).toBe(true);
  });

  it.each([
    new Error('Request failed with status code 500'),
    'Failed to fetch dynamically imported module',
    undefined,
  ])('ignores %s', (error) => {
    expect(isChunkLoadError(error)).toBe(false);
  });
});

describe('reloadForChunkLoadError', () => {
  it('reloads once and records when', () => {
    const reload = mockReload();

    expect(reloadForChunkLoadError(NOW)).toBe(true);
    expect(reloadForChunkLoadError(NOW)).toBe(true);

    expect(reload).toHaveBeenCalledTimes(1);
    expect(isChunkReloadInProgress()).toBe(true);
    expect(window.sessionStorage.getItem(CHUNK_RELOAD_GUARD_KEY)).toBe(String(NOW));
  });

  it('refuses to reload again soon after a reload', () => {
    const reload = mockReload();
    window.sessionStorage.setItem(CHUNK_RELOAD_GUARD_KEY, String(NOW - 1_000));

    expect(reloadForChunkLoadError(NOW)).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });

  it('reloads again once the guard window has passed', () => {
    const reload = mockReload();
    window.sessionStorage.setItem(CHUNK_RELOAD_GUARD_KEY, String(NOW - CHUNK_RELOAD_GUARD_MS - 1));

    expect(reloadForChunkLoadError(NOW)).toBe(true);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it('does not reload while offline', () => {
    const reload = mockReload();
    vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false);

    expect(reloadForChunkLoadError(NOW)).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });
});

describe('installChunkLoadRecovery', () => {
  it('reloads and swallows a failed lazy import', () => {
    const reload = mockReload();
    const uninstall = installChunkLoadRecovery();

    const event = preloadError(chunkError());
    window.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(true);
    expect(reload).toHaveBeenCalledTimes(1);
    uninstall();
  });

  it('lets the error through when the guard forbids a reload', () => {
    const reload = mockReload();
    window.sessionStorage.setItem(CHUNK_RELOAD_GUARD_KEY, String(Date.now()));
    const uninstall = installChunkLoadRecovery();

    const event = preloadError(chunkError());
    window.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(false);
    expect(reload).not.toHaveBeenCalled();
    uninstall();
  });

  it('leaves a missing plugin bundle to its loader and recovers Studio files afterwards', async () => {
    const reload = mockReload();
    const uninstall = installChunkLoadRecovery();
    const pluginError = new TypeError(
      'Failed to fetch dynamically imported module: http://localhost/plugin-ui/example/index.js'
    );

    try {
      await expect(importPluginBundle(viteWrappedImport(pluginError))).rejects.toBe(pluginError);
      expect(reload).not.toHaveBeenCalled();
      expect(isChunkReloadInProgress()).toBe(false);
      expect(window.sessionStorage.getItem(CHUNK_RELOAD_GUARD_KEY)).toBeNull();

      const studioFile = preloadError(chunkError());
      window.dispatchEvent(studioFile);
      expect(studioFile.defaultPrevented).toBe(true);
      expect(reload).toHaveBeenCalledTimes(1);
    } finally {
      uninstall();
    }
  });

  it('recovers Studio files again once a stalled plugin import outlasts its window', async () => {
    vi.useFakeTimers();
    const reload = mockReload();
    const uninstall = installChunkLoadRecovery();
    let settleStalled = () => {};

    try {
      const stalled = importPluginBundle(
        () =>
          new Promise<void>((resolve) => {
            settleStalled = resolve;
          })
      );
      const during = preloadError(chunkError());
      window.dispatchEvent(during);
      expect(during.defaultPrevented).toBe(false);

      vi.advanceTimersByTime(PLUGIN_IMPORT_WINDOW_MS);
      const after = preloadError(chunkError());
      window.dispatchEvent(after);
      expect(after.defaultPrevented).toBe(true);
      expect(reload).toHaveBeenCalledTimes(1);

      // The late settlement must not end the window of another import that is still running.
      settleStalled();
      await stalled;
      let settleNext = () => {};
      const next = importPluginBundle(
        () =>
          new Promise<void>((resolve) => {
            settleNext = resolve;
          })
      );
      const duringNext = preloadError(chunkError());
      window.dispatchEvent(duringNext);
      expect(duringNext.defaultPrevented).toBe(false);
      settleNext();
      await next;
    } finally {
      uninstall();
      vi.useRealTimers();
    }
  });

  it('ignores errors that are not missing files, and stops after uninstall', () => {
    const reload = mockReload();
    const uninstall = installChunkLoadRecovery();

    const other = preloadError(new SyntaxError('Unexpected token'));
    window.dispatchEvent(other);
    expect(other.defaultPrevented).toBe(false);

    uninstall();
    const afterUninstall = preloadError(chunkError());
    window.dispatchEvent(afterUninstall);
    expect(afterUninstall.defaultPrevented).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });
});
