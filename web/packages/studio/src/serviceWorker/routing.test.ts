// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  CACHE_PREFIX,
  cacheNameFor,
  classifyRequest,
  forEachLimited,
  isHashedAsset,
  reusableCacheNames,
  staleCacheNames,
} from '@studio/serviceWorker/routing';

const SCOPE = 'https://helix.example.com/studio/';

const get = (url: string, mode = 'cors') => ({ method: 'GET', mode, url });

describe('classifyRequest', () => {
  it('treats in-scope navigations as navigate, including deep links', () => {
    expect(classifyRequest(get(SCOPE, 'navigate'), SCOPE)).toBe('navigate');
    expect(classifyRequest(get(`${SCOPE}workspaces/default/models`, 'navigate'), SCOPE)).toBe(
      'navigate'
    );
  });

  it('caches hashed assets and vendor bundles', () => {
    expect(classifyRequest(get(`${SCOPE}assets/index-abc123.js`), SCOPE)).toBe('static');
    expect(classifyRequest(get(`${SCOPE}vendor/react.js`), SCOPE)).toBe('static');
  });

  it.each([
    ['platform APIs', 'https://helix.example.com/apis/models/v2/workspaces'],
    ['plugin bundles', 'https://helix.example.com/plugin-ui/example/index.js'],
    ['health probes', 'https://helix.example.com/health/ready'],
    ['cross-origin requests', 'https://login.example.com/studio/assets/x.js'],
    ['other in-scope files', `${SCOPE}manifest.webmanifest`],
    ['the worker script itself', `${SCOPE}sw.js`],
  ])('passes through %s', (_label, url) => {
    expect(classifyRequest(get(url), SCOPE)).toBe('passthrough');
  });

  it('passes through out-of-scope navigations', () => {
    expect(classifyRequest(get('https://helix.example.com/docs', 'navigate'), SCOPE)).toBe(
      'passthrough'
    );
  });

  it('passes through non-GET requests', () => {
    expect(
      classifyRequest({ method: 'POST', mode: 'cors', url: `${SCOPE}telemetry/v1/traces` }, SCOPE)
    ).toBe('passthrough');
  });
});

describe('cache naming', () => {
  it('keys the cache by build and config version', () => {
    expect(cacheNameFor('b1', 'c1')).toBe(`${CACHE_PREFIX}b1-c1`);
    expect(cacheNameFor('b1', 'c1')).not.toBe(cacheNameFor('b1', 'c2'));
  });

  it('prunes only this worker’s caches from other versions', () => {
    const current = cacheNameFor('b2', 'c1');
    expect(
      staleCacheNames([cacheNameFor('b1', 'c1'), current, 'someone-elses-cache'], current)
    ).toEqual([cacheNameFor('b1', 'c1')]);
  });
});

describe('cache reuse across builds', () => {
  it('treats only content-hashed output as reusable', () => {
    expect(isHashedAsset('assets/index-abc123.js')).toBe(true);
    expect(isHashedAsset('vendor/react.js')).toBe(false);
  });

  it('reuses earlier builds only when the runtime config matches', () => {
    const current = cacheNameFor('b2', 'c1');
    expect(
      reusableCacheNames(
        [cacheNameFor('b1', 'c1'), cacheNameFor('b1', 'c2'), current, 'other-cache'],
        current
      )
    ).toEqual([cacheNameFor('b1', 'c1')]);
  });

  it('matches an unrewritten config marker consistently', () => {
    const current = cacheNameFor('b2', 'STUDIO_UI_SW_CONFIG_VERSION');
    expect(
      reusableCacheNames([cacheNameFor('b1', 'STUDIO_UI_SW_CONFIG_VERSION')], current)
    ).toHaveLength(1);
  });
});

describe('forEachLimited', () => {
  it('never runs more than the limit at once and visits every item', async () => {
    let inFlight = 0;
    let peak = 0;
    const seen: number[] = [];
    await forEachLimited([1, 2, 3, 4, 5, 6, 7], 3, async (n) => {
      inFlight++;
      peak = Math.max(peak, inFlight);
      await new Promise((resolve) => setTimeout(resolve, 1));
      seen.push(n);
      inFlight--;
    });
    expect(peak).toBe(3);
    expect(seen.sort()).toEqual([1, 2, 3, 4, 5, 6, 7]);
  });

  it('keeps going past failed items', async () => {
    const seen: number[] = [];
    await forEachLimited([1, 2, 3], 1, async (n) => {
      if (n === 2) throw new Error('offline');
      seen.push(n);
    });
    expect(seen).toEqual([1, 3]);
  });
});
