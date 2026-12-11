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
 * build, such as plugin bundles. Those go through importPluginBundle so they don't reload.
 */

export const CHUNK_RELOAD_GUARD_KEY = 'nemo-studio:chunk-load-reload-at';
export const CHUNK_RELOAD_GUARD_MS = 60_000;
/** Longest a plugin import keeps the listener from reloading, even if it never settles. */
export const PLUGIN_IMPORT_WINDOW_MS = 10_000;

// Each browser words a failed dynamic import differently; Vite adds its own for CSS.
const CHUNK_LOAD_ERROR_PATTERNS: readonly RegExp[] = [
  /Failed to fetch dynamically imported module/i, // Chromium
  /error loading dynamically imported module/i, // Firefox
  /Importing a module script failed/i, // Safari
  /Unable to preload CSS/i, // Vite's preload helper
];

let reloadInProgress = false;
let pluginImportsInFlight = 0;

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
 * Imports a plugin bundle with *load*. A missing plugin bundle is not a sign of a stale Studio
 * build, so the listener ignores failures while this import runs, for at most
 * PLUGIN_IMPORT_WINDOW_MS. A reload would also cancel any navigation under way, such as the
 * redirect to sign in.
 */
export const importPluginBundle = async <T>(load: () => Promise<T>): Promise<T> => {
  let inFlight = true;
  const end = () => {
    if (inFlight) {
      inFlight = false;
      pluginImportsInFlight -= 1;
    }
  };
  pluginImportsInFlight += 1;
  const timer = setTimeout(end, PLUGIN_IMPORT_WINDOW_MS);
  try {
    return await load();
  } finally {
    clearTimeout(timer);
    end();
  }
};

/**
 * Reloads instead of failing when Vite cannot load a lazily imported file. Call once, before the
 * app's first dynamic import. Returns a function that removes the listener.
 */
export const installChunkLoadRecovery = (): (() => void) => {
  const onPreloadError = (event: VitePreloadErrorEvent) => {
    if (pluginImportsInFlight > 0) {
      return;
    }
    if (isChunkLoadError(event.payload) && reloadForChunkLoadError()) {
      event.preventDefault();
    }
  };
  window.addEventListener('vite:preloadError', onPreloadError);
  return () => window.removeEventListener('vite:preloadError', onPreloadError);
};

/** Forgets an in-progress reload and any plugin imports in flight. For tests. */
export const resetChunkLoadRecovery = (): void => {
  reloadInProgress = false;
  pluginImportsInFlight = 0;
};
