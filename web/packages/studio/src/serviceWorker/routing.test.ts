// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  CACHE_PREFIX,
  cacheNameFor,
  classifyRequest,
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
