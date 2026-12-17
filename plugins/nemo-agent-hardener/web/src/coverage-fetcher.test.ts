// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it, vi } from 'vitest';

vi.mock('axios', () => ({ default: vi.fn(async () => ({ data: { value: 2 } })) }));

import axios from 'axios';
import { apiUrl, authHeader, configureClient, customFetch } from './api/fetcher';

describe('generated-client fetcher', () => {
  it('handles an unconfigured client and then merges configured auth and request headers', async () => {
    expect(apiUrl('/relative')).toBe('/relative');
    expect(authHeader()).toEqual({});

    configureClient({ baseUrl: 'http://platform', getAccessToken: () => 'token' });
    vi.mocked(axios).mockResolvedValueOnce({ data: { value: 3 } } as never);
    await expect(
      customFetch({ url: '/items', method: 'POST', headers: { 'X-Test': 'yes' } })
    ).resolves.toEqual({ value: 3 });
    expect(vi.mocked(axios)).toHaveBeenCalledWith(
      expect.objectContaining({
        url: 'http://platform/items',
        headers: {
          'X-Source': 'NeMo Studio',
          Authorization: 'Bearer token',
          'X-Test': 'yes',
        },
        paramsSerializer: { indexes: null },
      })
    );
  });
});
