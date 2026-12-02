// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { logger } from '@nemo/common/src/utils/logger';
import { afterPageLoad, registerServiceWorker } from '@studio/serviceWorker/register';

const makeContainer = () =>
  ({ register: vi.fn().mockResolvedValue({}) }) as unknown as ServiceWorkerContainer;

describe('registerServiceWorker', () => {
  it('registers the worker scoped to the app base URL', async () => {
    const container = makeContainer();

    await registerServiceWorker({ baseUrl: '/studio/', container });

    expect(container.register).toHaveBeenCalledWith('/studio/sw.js', {
      scope: '/studio/',
      type: 'classic',
    });
  });

  it('normalizes a base URL without a trailing slash, as fastapi builds produce', async () => {
    const container = makeContainer();

    await registerServiceWorker({ baseUrl: '/studio', container });

    expect(container.register).toHaveBeenCalledWith('/studio/sw.js', {
      scope: '/studio/',
      type: 'classic',
    });
  });

  it('swallows registration failures', async () => {
    const container = makeContainer();
    vi.mocked(container.register).mockRejectedValue(new Error('insecure context'));
    const warn = vi.spyOn(logger, 'warn').mockImplementation(() => {});

    await expect(registerServiceWorker({ baseUrl: '/', container })).resolves.toBeUndefined();
    expect(warn).toHaveBeenCalledWith('Service worker registration failed', expect.any(Error));
  });
});

describe('afterPageLoad', () => {
  const docIn = (readyState: DocumentReadyState) => {
    const view = new EventTarget();
    return { doc: { readyState, defaultView: view } as unknown as Document, view };
  };

  it('runs immediately when the page already loaded (WebKit ordering)', () => {
    const callback = vi.fn();
    afterPageLoad(callback, docIn('complete').doc);
    expect(callback).toHaveBeenCalledTimes(1);
  });

  it('waits for the load event while the page is still loading', () => {
    const callback = vi.fn();
    const { doc, view } = docIn('interactive');

    afterPageLoad(callback, doc);
    expect(callback).not.toHaveBeenCalled();

    view.dispatchEvent(new Event('load'));
    view.dispatchEvent(new Event('load'));
    expect(callback).toHaveBeenCalledTimes(1);
  });
});
