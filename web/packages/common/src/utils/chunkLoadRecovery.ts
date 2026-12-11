// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { browserPage } from '@nemo/common/src/utils/browserPage';
import { logger } from '@nemo/common/src/utils/logger';

/*
 * Recovers from a lazily loaded file that no longer exists on the server.
 *
 * Studio's build names every JS and CSS file after a hash of its content, and an upgrade replaces
 * them all. A tab opened before the upgrade still runs the old code, so the first time it lazily
 * loads a page it asks for a file the server no longer has. Reloading fetches the current build.
 * A timestamp in sessionStorage (per tab, survives the reload) stops this from looping: if the
 * reloaded page fails the same way within CHUNK_RELOAD_GUARD_MS, the error is shown instead.
 *
 * Vite reports every failed dynamic import this way, including files that are not part of Studio's
 * build, such as plugin bundles. Those go through importOutsideStudioBuild so they never reload.
 */

export const CHUNK_RELOAD_GUARD_KEY = 'nemo-studio:chunk-load-reload-at';
export const CHUNK_RELOAD_GUARD_MS = 60_000;

// Each browser words a failed dynamic import differently; Vite adds its own for CSS.
const CHUNK_LOAD_ERROR_PATTERNS: readonly RegExp[] = [
  /Failed to fetch dynamically imported module/i, // Chromium
  /error loading dynamically imported module/i, // Firefox
  /Importing a module script failed/i, // Safari
  /Unable to preload CSS/i, // Vite's preload helper
];

let reloadInProgress = false;
let importsOutsideStudioBuild = 0;

/** Whether *error* is a browser's report that a lazily loaded JS or CSS file failed to load. */
export const isChunkLoadError = (error: unknown): boolean =>
  error instanceof Error &&
  CHUNK_LOAD_ERROR_PATTERNS.some((pattern) => pattern.test(error.message));

/** Whether an automatic reload is allowed now: online, and none in the last CHUNK_RELOAD_GUARD_MS. */
export const canReloadForChunkLoadError = (now: number = Date.now()): boolean => {
  // Offline, the same message means "no network", and a reload would land on the browser's error page.
  if (typeof navigator !== 'undefined' && navigator.onLine === false) {
    return false;
  }
  try {
    const lastReloadAt = Number(window.sessionStorage.getItem(CHUNK_RELOAD_GUARD_KEY));
    return !(lastReloadAt > 0 && Math.abs(now - lastReloadAt) < CHUNK_RELOAD_GUARD_MS);
  } catch {
    // Without sessionStorage there is no loop guard, so never reload automatically.
    return false;
  }
};

/** Whether this page is already reloading to recover; it is about to go away. */
export const isChunkReloadInProgress = (): boolean => reloadInProgress;

/** Reloads to pick up the current build unless the loop guard forbids it. Returns whether it reloads. */
export const reloadForChunkLoadError = (now: number = Date.now()): boolean => {
  if (reloadInProgress) {
    return true;
  }
  if (!canReloadForChunkLoadError(now)) {
    return false;
  }
  try {
    window.sessionStorage.setItem(CHUNK_RELOAD_GUARD_KEY, String(now));
  } catch {
    return false;
  }
  reloadInProgress = true;
  logger.info(
    'A Studio file failed to load, likely after an upgrade. Reloading to get the current version.'
  );
  browserPage.reload();
  return true;
};

/**
 * Runs *load*, a dynamic import of a file that is not part of Studio's build, such as a plugin
 * bundle. If it fails, the error reaches the caller and the page is not reloaded: a reload cannot
 * bring back a file the server never had, and it would cancel any navigation under way, such as
 * the redirect to sign in.
 *
 * Browsers do not all name the file in the error, so the listener skips every failure while such
 * an import is in flight. Plugins load once, at startup, so the window is short. A Studio file that
 * fails in it still reloads when a route error element (RootErrorElement, RouteErrorPanel) catches
 * the error, through useReloadOnChunkLoadError. Anywhere else, such as a component's own error
 * boundary or an import outside React, the error is shown instead.
 */
export const importOutsideStudioBuild = async <T>(load: () => Promise<T>): Promise<T> => {
  importsOutsideStudioBuild += 1;
  try {
    return await load();
  } finally {
    importsOutsideStudioBuild -= 1;
  }
};

/**
 * Reloads instead of failing when Vite cannot load a lazily imported file. Call once, before the
 * app's first dynamic import. Returns a function that removes the listener.
 */
export const installChunkLoadRecovery = (): (() => void) => {
  const onPreloadError = (event: VitePreloadErrorEvent) => {
    if (importsOutsideStudioBuild > 0) {
      return;
    }
    if (isChunkLoadError(event.payload) && reloadForChunkLoadError()) {
      event.preventDefault();
    }
  };
  window.addEventListener('vite:preloadError', onPreloadError);
  return () => window.removeEventListener('vite:preloadError', onPreloadError);
};

/** Forgets an in-progress reload and any imports outside the build. For tests. */
export const resetChunkLoadRecovery = (): void => {
  reloadInProgress = false;
  importsOutsideStudioBuild = 0;
};
