// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { logger } from '@nemo/common/src/utils/logger';

export interface ServiceWorkerOptions {
  /** Whether the PWA is enabled for this deployment (`studio.feature_flags.pwa_enabled`). */
  readonly enabled: boolean;
  /** Vite base URL the app is served from, e.g. `/studio/` (or `/studio` — fastapi builds omit the slash). */
  readonly baseUrl: string;
  readonly container?: ServiceWorkerContainer | undefined;
}

/**
 * Registers the Studio service worker, or — when the PWA is disabled —
 * unregisters any worker a previous deployment installed in Studio's scope,
 * so turning the flag off is a working kill switch.
 */
export async function syncServiceWorker({
  enabled,
  baseUrl,
  container = typeof navigator === 'undefined' ? undefined : navigator.serviceWorker,
}: ServiceWorkerOptions): Promise<void> {
  if (!container) return;

  // Scope must end in '/' or it would cover sibling paths like /studio-foo,
  // and the script URL would collapse to /studiosw.js.
  const base = baseUrl.endsWith('/') ? baseUrl : `${baseUrl}/`;
  const scope = new URL(base, window.location.origin).href;

  try {
    if (enabled) {
      await container.register(`${base}sw.js`, { scope: base, type: 'classic' });
      return;
    }

    const registrations = await container.getRegistrations();
    await Promise.all(
      registrations
        .filter((registration) => registration.scope === scope)
        .map((registration) => registration.unregister())
    );
  } catch (error) {
    // The app works without a worker; never let this block or break it.
    logger.warn('Service worker sync failed', error);
  }
}
