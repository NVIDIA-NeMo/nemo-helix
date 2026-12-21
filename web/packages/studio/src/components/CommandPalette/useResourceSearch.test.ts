// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { modelsListModels } from '@nemo/sdk/generated/platform/models';
import { RESOURCE_TYPES } from '@studio/components/CommandPalette/useResourceSearch';
import { DEFAULT_CUSTOM_MODELS_FILTER } from '@studio/components/dataViews/CustomModelsDataView/constants';

const env = vi.hoisted(() => ({ detailsEnabled: true }));

vi.mock('@studio/constants/environment', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/constants/environment')>()),
  get MODEL_DETAILS_ENABLED() {
    return env.detailsEnabled;
  },
}));

vi.mock('@nemo/sdk/generated/platform/models', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/models')>()),
  modelsListModels: vi.fn(),
}));

const signal = new AbortController().signal;
const find = (key: string) => RESOURCE_TYPES.find((type) => type.key === key)!;
const respond = (data: unknown[]) =>
  vi.mocked(modelsListModels).mockResolvedValue({ data } as never);

describe('model resource search', () => {
  beforeEach(() => {
    env.detailsEnabled = true;
    vi.mocked(modelsListModels).mockReset();
  });

  it('links base models to the catalog, including ones that carry adapters', async () => {
    respond([
      { name: 'llama', adapters: [{ name: 'lora-1' }] },
      { name: 'tuned', base_model: 'default/llama' },
    ]);
    const results = await find('models').search('default', 'l', signal);
    expect(results.map((r) => r.path)).toEqual(['/workspaces/default/base-models/llama']);
    const params = vi.mocked(modelsListModels).mock.calls[0][1]!;
    expect(params.page_size).toBe(20);
    expect(JSON.parse(params.filter as unknown as string)).toEqual({
      $and: [{ name: { $like: 'l' } }, { 'data.base_model': { $eq: null } }],
    });
  });

  it('links full fine-tunes and matching adapters under Fine-tuning', async () => {
    respond([
      { name: 'tuned', base_model: 'default/llama', adapters: [{ name: 'a1' }, { name: 'zzz' }] },
      { name: 'llama-x', adapters: [{ name: 'a2' }] },
    ]);
    const results = await find('fine-tuned').search('default', 'a', signal);
    expect(results.map((r) => r.path)).toEqual([
      '/workspaces/default/fine-tune/models/tuned',
      '/workspaces/default/fine-tune/models/tuned/adapters/a1',
      '/workspaces/default/fine-tune/models/llama-x/adapters/a2',
    ]);
    const params = vi.mocked(modelsListModels).mock.calls[0][1]!;
    expect(params.page_size).toBe(20);
    expect(JSON.parse(params.filter as unknown as string)).toEqual({
      $and: [{ name: { $like: 'a' } }, DEFAULT_CUSTOM_MODELS_FILTER],
    });
  });

  it('falls back to the catalog URL when model details are off', async () => {
    env.detailsEnabled = false;
    respond([{ name: 'tuned', base_model: 'default/llama', adapters: [{ name: 'a1' }] }]);
    const results = await find('fine-tuned').search('default', '', signal);
    expect(results.map((r) => r.path)).toEqual([
      '/workspaces/default/base-models/tuned',
      '/workspaces/default/base-models/tuned',
    ]);
  });
});
