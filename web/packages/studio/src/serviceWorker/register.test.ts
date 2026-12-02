// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { logger } from '@nemo/common/src/utils/logger';
import { syncServiceWorker } from '@studio/serviceWorker/register';

const registration = (scope: string) => ({
  scope,
  unregister: vi.fn().mockResolvedValue(true),
});

const makeContainer = (registrations: ReturnType<typeof registration>[] = []) =>
  ({
    register: vi.fn().mockResolvedValue({}),
    getRegistrations: vi.fn().mockResolvedValue(registrations),
  }) as unknown as ServiceWorkerContainer;

describe('syncServiceWorker', () => {
  it('registers the worker scoped to the app base URL when enabled', async () => {
    const container = makeContainer();

    await syncServiceWorker({ enabled: true, baseUrl: '/studio/', container });

    expect(container.register).toHaveBeenCalledWith('/studio/sw.js', {
      scope: '/studio/',
      type: 'classic',
    });
    expect(container.getRegistrations).not.toHaveBeenCalled();
  });

  it('normalizes a base URL without a trailing slash, as fastapi builds produce', async () => {
    const container = makeContainer();

    await syncServiceWorker({ enabled: true, baseUrl: '/studio', container });

    expect(container.register).toHaveBeenCalledWith('/studio/sw.js', {
      scope: '/studio/',
      type: 'classic',
    });
  });

  it('unregisters only Studio-scoped workers when disabled', async () => {
    const studio = registration(`${window.location.origin}/studio/`);
    const other = registration(`${window.location.origin}/other/`);
    const container = makeContainer([studio, other]);

    await syncServiceWorker({ enabled: false, baseUrl: '/studio/', container });

    expect(container.register).not.toHaveBeenCalled();
    expect(studio.unregister).toHaveBeenCalled();
    expect(other.unregister).not.toHaveBeenCalled();
  });

  it('does nothing when service workers are unsupported', async () => {
    await expect(
      syncServiceWorker({ enabled: true, baseUrl: '/', container: undefined })
    ).resolves.toBeUndefined();
  });

  it('swallows registration failures', async () => {
    const container = makeContainer();
    vi.mocked(container.register).mockRejectedValue(new Error('insecure context'));
    const warn = vi.spyOn(logger, 'warn').mockImplementation(() => {});

    await expect(
      syncServiceWorker({ enabled: true, baseUrl: '/', container })
    ).resolves.toBeUndefined();
    expect(warn).toHaveBeenCalledWith('Service worker sync failed', expect.any(Error));
  });
});
