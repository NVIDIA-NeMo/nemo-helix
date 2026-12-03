// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/// <reference lib="webworker" />

// Studio service worker. Built as a standalone bundle by the
// `studio-service-worker` plugin in vite.config.ts (production builds only)
// and type-checked with tsconfig.sw.json, since WebWorker and DOM lib types
// can't share one program.
//
// Strategy:
// - Navigations: network-first; on success the HTML is stored as the app
//   shell, offline the cached shell is served. Network-first keeps runtime
//   config (STUDIO_UI_* markers rewritten into index.html at server startup)
//   and new deploys live on every load.
// - Hashed assets + vendor bundles: the whole build is precached at install
//   (throttled, reusing unchanged hashed chunks from the previous build's
//   cache), then served cache-first from a cache keyed by build and
//   runtime-config version (see cacheNameFor).
// - Everything else (APIs, plugin bundles, telemetry, OIDC, non-GET): untouched.

import {
  cacheNameFor,
  classifyRequest,
  forEachLimited,
  isHashedAsset,
  reusableCacheNames,
  SHELL_CACHE_KEY,
  staleCacheNames,
} from '@studio/serviceWorker/routing';

declare const self: ServiceWorkerGlobalScope;

// Replaced at build time with a hash of the emitted bundle and vendor files.
declare const __STUDIO_SW_BUILD_ID__: string;
// Replaced at build time with scope-relative URLs of every JS/CSS file in the
// build plus the vendor bundles.
declare const __STUDIO_SW_PRECACHE__: readonly string[];

// The Studio FastAPI service rewrites this marker at startup with a hash of
// the runtime config it injects into the bundle. Left as-is (still a valid,
// stable string) when the bundle is served without that rewriting.
const CONFIG_VERSION = 'STUDIO_UI_SW_CONFIG_VERSION';

const CACHE_NAME = cacheNameFor(__STUDIO_SW_BUILD_ID__, CONFIG_VERSION);
const SCOPE = self.registration.scope;

// Concurrent precache downloads. Low enough to leave the browser's per-host
// connections free for the app's own API calls while it starts up.
const PRECACHE_CONCURRENCY = 4;

const isCacheable = (response: Response): boolean => response.ok && response.type === 'basic';

// Look up entries by URL alone. Servers and proxies often add `Vary` (Vite's
// preview server sends `Vary: Origin`, nginx commonly `Vary: Accept-Encoding`),
// and the Cache API honors it: an entry stored from the worker's own fetch has
// no Origin header, while the page's module-script requests do, so every
// lookup would miss and offline navigation would fail. Everything cached here
// is same-origin and fixed per URL within a cache version, so Vary can't
// select different bytes.
const BY_URL: CacheQueryOptions = { ignoreVary: true };

/** A copy of *url* from an earlier build's cache, when its bytes can't have changed. */
async function reusedResponse(url: string, earlierCaches: Cache[]): Promise<Response | undefined> {
  for (const earlier of earlierCaches) {
    const match = await earlier.match(url, BY_URL);
    if (match) return match;
  }
  return undefined;
}

async function precache(): Promise<void> {
  const cache = await caches.open(CACHE_NAME);
  const earlierCaches = await Promise.all(
    reusableCacheNames(await caches.keys(), CACHE_NAME).map((name) => caches.open(name))
  );

  // Best effort throughout: a file that fails here is cached on first use
  // instead, so it never blocks installation.
  try {
    const shell = await fetch(new Request(SCOPE, { cache: 'reload' }));
    if (isCacheable(shell)) await cache.put(SHELL_CACHE_KEY, shell);
  } catch {
    // Offline during install; the shell is cached on the next navigation.
  }

  await forEachLimited(__STUDIO_SW_PRECACHE__, PRECACHE_CONCURRENCY, async (path) => {
    const url = new URL(path, SCOPE).href;
    if (await cache.match(url, BY_URL)) return;
    const reused = isHashedAsset(path) ? await reusedResponse(url, earlierCaches) : undefined;
    if (reused) {
      await cache.put(url, reused);
      return;
    }
    const response = await fetch(url);
    if (isCacheable(response)) await cache.put(url, response);
  });
}

async function handleNavigation(event: FetchEvent): Promise<Response> {
  const cache = await caches.open(CACHE_NAME);
  try {
    const preloaded = (await event.preloadResponse) as Response | undefined;
    const response = preloaded ?? (await fetch(event.request));
    const contentType = response.headers.get('content-type') ?? '';
    if (isCacheable(response) && contentType.includes('text/html')) {
      event.waitUntil(cache.put(SHELL_CACHE_KEY, response.clone()));
    }
    return response;
  } catch (error) {
    const shell = await cache.match(SHELL_CACHE_KEY, BY_URL);
    if (shell) return shell;
    throw error;
  }
}

async function handleStatic(event: FetchEvent): Promise<Response> {
  const cache = await caches.open(CACHE_NAME);
  const cached = await cache.match(event.request, BY_URL);
  if (cached) return cached;
  const response = await fetch(event.request);
  if (isCacheable(response)) {
    event.waitUntil(cache.put(event.request, response.clone()));
  }
  return response;
}

self.addEventListener('install', (event) => {
  // Activate immediately: navigations are network-first, so a new worker never
  // serves a page an older one rendered, and there is no pinned precache that
  // an open tab depends on.
  event.waitUntil(precache().then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    (async () => {
      const stale = staleCacheNames(await caches.keys(), CACHE_NAME);
      await Promise.all(stale.map((name) => caches.delete(name)));
      // Overlap the navigation request with worker start-up.
      await self.registration.navigationPreload?.enable();
      await self.clients.claim();
    })()
  );
});

self.addEventListener('fetch', (event) => {
  const strategy = classifyRequest(event.request, SCOPE);
  if (strategy === 'navigate') {
    event.respondWith(handleNavigation(event));
  } else if (strategy === 'static') {
    event.respondWith(handleStatic(event));
  }
  // 'passthrough': no respondWith, so the browser handles it normally.
});
