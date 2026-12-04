// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { platformFetch } from './platformRequest';
import { streamFetch } from './streamFetch';

vi.mock('./platformRequest', () => ({
  platformFetch: vi.fn(async () => new Response('{"kind":"done"}\n')),
}));

describe('streamFetch', () => {
  it('posts a JSON body through platformFetch and returns the unread response', async () => {
    const signal = new AbortController().signal;

    const response = await streamFetch(
      {
        url: '/apis/example/preview',
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        data: { num_records: 10 },
        signal,
      },
      { headers: { Authorization: 'Bearer token' } }
    );

    expect(platformFetch).toHaveBeenLastCalledWith('/apis/example/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: 'Bearer token' },
      body: '{"num_records":10}',
      signal,
    });
    expect(response.bodyUsed).toBe(false);
  });

  it('encodes query params and sends no body for a GET', async () => {
    await streamFetch({
      url: '/apis/example/logs',
      method: 'GET',
      params: { tail: 5, level: ['info', 'error'] },
    });

    expect(platformFetch).toHaveBeenLastCalledWith(
      '/apis/example/logs?tail=5&level=info&level=error',
      {
        method: 'GET',
        headers: {},
        body: undefined,
        signal: undefined,
      }
    );
  });
});
