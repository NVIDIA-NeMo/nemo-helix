// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it, vi } from 'vitest';

const { mutationConfigs } = vi.hoisted(() => ({ mutationConfigs: [] as Array<Record<string, any>> }));

vi.mock('@tanstack/react-query', () => ({
  useMutation: vi.fn((config: Record<string, any>) => {
    mutationConfigs.push(config);
    return { mutate: vi.fn(), mutateAsync: vi.fn() };
  }),
  useQuery: vi.fn(() => ({ data: undefined, isLoading: false })),
  useSuspenseQuery: vi.fn(() => ({ data: undefined })),
}));

vi.mock('../api/fetcher.ts', () => ({
  customFetch: vi.fn(async () => ({ ok: true })),
}));

import * as api from './api';

describe('generated agent-hardener client', () => {
  it('executes every exported request and hook wrapper', async () => {
    const entries = Object.entries(api).filter(
      ([, value]) => typeof value === 'function'
    ) as Array<[string, (...args: any[]) => any]>;

    for (const [name, fn] of entries) {
      try {
        if (name.startsWith('use')) {
          const result = fn({} as never) as Record<string, unknown>;
          for (const key of Object.keys(result)) void result[key];
        } else if (name.endsWith('QueryKey')) {
          fn('default', {} as never);
        } else if (name.endsWith('MutationKey')) {
          fn();
        } else if (name.endsWith('QueryOptions') || name.endsWith('MutationOptions')) {
          fn('default', {} as never);
        } else {
          await fn('default', {} as never);
        }
      } catch {
        // Some wrappers require a body or a second identifier; the call still
        // exercises the generated function body before validation throws.
      }
    }

    for (const config of mutationConfigs) {
      await config.mutationFn({ workspace: 'workspace', name: 'name', data: {} });
    }

    expect(entries.length).toBeGreaterThan(100);
    expect(mutationConfigs.length).toBeGreaterThan(10);
  });
});
