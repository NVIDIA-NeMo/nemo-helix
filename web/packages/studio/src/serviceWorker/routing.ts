// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// Pure request-routing rules for the Studio service worker. Kept free of DOM
// and WebWorker types so it type-checks in both the app and the worker
// tsconfig, and can be unit-tested without a service worker runtime.

/** Prefix shared by every cache this worker owns, so activation can prune stale ones. */
export const CACHE_PREFIX = 'nemo-studio-';

/** Cache key under which the most recent app-shell HTML is stored. */
export const SHELL_CACHE_KEY = '__studio_shell__';

/**
 * How the worker handles a request:
 * - `navigate`: network-first page load, falling back to the cached app shell offline.
 * - `static`: build output with a stable URL per build (hashed assets, vendor
 *   bundles); cache-first within the current cache version.
 * - `passthrough`: not intercepted. API calls, plugin bundles, telemetry,
 *   OIDC, cross-origin and non-GET requests always go straight to the network.
 */
export type RequestStrategy = 'navigate' | 'static' | 'passthrough';

export interface RequestInfo {
  readonly method: string;
  readonly mode: string;
  readonly url: string;
}

/** Scope-relative path prefixes whose contents are fixed for a given build + config. */
const STATIC_PREFIXES = ['assets/', 'vendor/'] as const;

/**
 * Prefix of Vite's content-hashed output. A file here keeps its URL only while
 * its bytes are unchanged (for a given runtime config), so a cached copy can be
 * carried over to the next build's cache instead of downloaded again. Vendor
 * bundles have fixed names, so they are always re-fetched.
 */
const HASHED_ASSET_PREFIX = 'assets/';

export function classifyRequest(request: RequestInfo, scope: string): RequestStrategy {
  if (request.method !== 'GET') return 'passthrough';

  const url = new URL(request.url);
  const scopeUrl = new URL(scope);
  if (url.origin !== scopeUrl.origin) return 'passthrough';
  if (!url.pathname.startsWith(scopeUrl.pathname)) return 'passthrough';

  const relativePath = url.pathname.slice(scopeUrl.pathname.length);

  if (request.mode === 'navigate') {
    return 'navigate';
  }

  if (STATIC_PREFIXES.some((prefix) => relativePath.startsWith(prefix))) {
    return 'static';
  }

  return 'passthrough';
}

/**
 * Cache name for one build + runtime-config combination. The server rewrites
 * `STUDIO_UI_*` markers inside some hashed chunks at startup, so the same URL
 * can carry different bytes after a config change; keying the cache by config
 * version too keeps cache-first assets from going stale.
 */
export function cacheNameFor(buildId: string, configVersion: string): string {
  return `${CACHE_PREFIX}${buildId}-${configVersion}`;
}

/** True for content-hashed build output that may be reused across builds. */
export function isHashedAsset(scopeRelativePath: string): boolean {
  return scopeRelativePath.startsWith(HASHED_ASSET_PREFIX);
}

/**
 * Earlier caches whose hashed assets are safe to reuse: same runtime config
 * (chunks with injected STUDIO_UI_* values differ between configs under the
 * same URL), different build. Build IDs are hex, so the config version is
 * everything after the first '-' following the prefix.
 */
export function reusableCacheNames(
  cacheNames: readonly string[],
  currentCacheName: string
): string[] {
  const configOf = (name: string) => name.slice(CACHE_PREFIX.length).split('-').slice(1).join('-');
  const currentConfig = configOf(currentCacheName);
  return cacheNames.filter(
    (name) =>
      name.startsWith(CACHE_PREFIX) && name !== currentCacheName && configOf(name) === currentConfig
  );
}

/**
 * Runs *task* over *items* with at most *limit* in flight, so a full precache
 * doesn't monopolize the browser's per-host connections while the app is
 * loading its own data. Never rejects; failed items are simply skipped.
 */
export async function forEachLimited<T>(
  items: readonly T[],
  limit: number,
  task: (item: T) => Promise<unknown>
): Promise<void> {
  let next = 0;
  const worker = async () => {
    while (next < items.length) {
      const item = items[next++];
      try {
        await task(item);
      } catch {
        // Best effort: an item that fails is fetched on demand later.
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, worker));
}

/** Caches from earlier versions that activation should delete. */
export function staleCacheNames(cacheNames: readonly string[], currentCacheName: string): string[] {
  return cacheNames.filter((name) => name.startsWith(CACHE_PREFIX) && name !== currentCacheName);
}
