// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { logger } from '@nemo/common/src/utils/logger';

export interface ServiceWorkerOptions {
  /** Vite base URL the app is served from, e.g. `/studio/` (or `/studio` — fastapi builds omit the slash). */
  readonly baseUrl: string;
  readonly container?: ServiceWorkerContainer | undefined;
}

/** Registers the Studio service worker, scoped to the app's base URL. */
export async function registerServiceWorker({
  baseUrl,
  container = typeof navigator === 'undefined' ? undefined : navigator.serviceWorker,
}: ServiceWorkerOptions): Promise<void> {
  if (!container) return;

  // Scope must end in '/' or it would cover sibling paths like /studio-foo,
  // and the script URL would collapse to /studiosw.js.
  const base = baseUrl.endsWith('/') ? baseUrl : `${baseUrl}/`;

  try {
    await container.register(`${base}sw.js`, { scope: base, type: 'classic' });
  } catch (error) {
    // The app works without a worker (e.g. on plain HTTP); never let this break it.
    logger.warn('Service worker registration failed', error);
  }
}

/**
 * Runs *callback* once the page has finished loading, so registration never
 * competes with first-paint requests. If `load` already fired, it runs now:
 * WebKit (Safari, the cmux browser) can fire `load` before the app's entry
 * module finishes evaluating, so a bare `load` listener would never run.
 */
export function afterPageLoad(callback: () => void, doc: Document = document): void {
  if (doc.readyState === 'complete') {
    callback();
    return;
  }
  doc.defaultView?.addEventListener('load', callback, { once: true });
}
