// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { modelsListAdapters } from '@nemo/sdk/generated/platform/adapters';
import { modelsListModels } from '@nemo/sdk/generated/platform/models';
import { RESOURCE_TYPES } from '@studio/components/CommandPalette/useResourceSearch';

const env = vi.hoisted(() => ({ detailsEnabled: true, customizerEnabled: true }));

vi.mock('@studio/constants/environment', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/constants/environment')>()),
  get MODEL_DETAILS_ENABLED() {
    return env.detailsEnabled;
  },
  get CUSTOMIZER_ENABLED() {
    return env.customizerEnabled;
  },
}));

vi.mock('@nemo/sdk/generated/platform/models', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/models')>()),
  modelsListModels: vi.fn(),
}));

vi.mock('@nemo/sdk/generated/platform/adapters', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/adapters')>()),
  modelsListAdapters: vi.fn(),
}));

const signal = new AbortController().signal;
const find = (key: string) => RESOURCE_TYPES.find((type) => type.key === key)!;
const respond = (data: unknown[]) =>
  vi.mocked(modelsListModels).mockResolvedValue({ data } as never);
const respondAdapters = (data: unknown[]) =>
  vi.mocked(modelsListAdapters).mockResolvedValue({ data } as never);
// Model filters go out as JSON, since the query serializer mangles `$and`, `$or` and `null`.
const sentParams = () => {
  const params = vi.mocked(modelsListModels).mock.calls[0][1]!;
  return { ...params, filter: JSON.parse(params.filter as unknown as string) };
};

describe('model resource search', () => {
  beforeEach(() => {
    env.detailsEnabled = true;
    env.customizerEnabled = true;
    vi.mocked(modelsListModels).mockReset();
    vi.mocked(modelsListAdapters).mockReset();
  });

  it('links base models to the catalog, including ones that carry adapters', async () => {
    respond([
      { name: 'llama', adapters: [{ name: 'lora-1' }] },
      { name: 'tuned', base_model: 'default/llama' },
    ]);
    const results = await find('models').search('default', 'l', signal);
    expect(results.map((r) => r.path)).toEqual(['/workspaces/default/base-models/llama']);
    expect(sentParams()).toMatchObject({
      page_size: 20,
      filter: { $and: [{ name: { $like: 'l' } }, { 'data.base_model': { $eq: null } }] },
    });
  });

  it('finds full fine-tunes and adapters by their own names, newest first', async () => {
    respond([{ name: 'tuned-a', base_model: 'default/llama', updated_at: '2026-12-02T00:00:00Z' }]);
    respondAdapters([
      { name: 'lora-a', model: 'default/llama', updated_at: '2026-12-03T00:00:00Z' },
      { name: 'shared-a', model: 'team/mistral', updated_at: '2026-12-01T00:00:00Z' },
      { name: 'orphan-a', updated_at: '2026-12-04T00:00:00Z' },
      // The API falls back to the parent's bare entity ID when the parent can't be found.
      { name: 'lost-a', model: 'model-7f3a', updated_at: '2026-12-05T00:00:00Z' },
    ]);
    const results = await find('fine-tuned').search('default', 'a', signal);
    expect(results.map((r) => r.path)).toEqual([
      '/workspaces/default/fine-tune/models/llama/adapters/lora-a',
      '/workspaces/default/fine-tune/models/tuned-a',
      '/workspaces/team/fine-tune/models/mistral/adapters/shared-a',
    ]);
    expect(sentParams()).toMatchObject({
      page_size: 20,
      filter: { $and: [{ name: { $like: 'a' } }, { 'data.base_model': { $not: { $eq: null } } }] },
    });
    expect(vi.mocked(modelsListAdapters).mock.calls[0][1]).toEqual({
      page_size: 20,
      sort: '-updated_at',
      filter: { name: { $like: 'a' } },
    });
  });

  it('keeps the newest 20 across both lists', async () => {
    const at = (day: number) => `2026-11-${String(day).padStart(2, '0')}T00:00:00Z`;
    respond(
      Array.from({ length: 15 }, (_, i) => ({
        name: `m${i}`,
        base_model: 'default/llama',
        updated_at: at(i * 2 + 1),
      }))
    );
    respondAdapters(
      Array.from({ length: 15 }, (_, i) => ({
        name: `a${i}`,
        model: 'default/llama',
        updated_at: at(i * 2 + 2),
      }))
    );
    const results = await find('fine-tuned').search('default', '', signal);
    expect(results).toHaveLength(20);
    expect(results[0].name).toBe('a14');
    expect(results.at(-1)!.name).toBe('m5');
  });

  it('falls back to the Fine-tuning side panel when model details are off', async () => {
    env.detailsEnabled = false;
    respond([{ name: 'tuned', base_model: 'default/llama' }]);
    respondAdapters([{ name: 'a1', model: 'team/llama' }]);
    const results = await find('fine-tuned').search('default', '', signal);
    expect(results.map((r) => r.path)).toEqual([
      '/workspaces/default/fine-tune/models/tuned/details',
      '/workspaces/team/fine-tune/models/llama/adapters/a1/details',
    ]);
  });

  it('keeps model results when the adapters request fails', async () => {
    respond([{ name: 'tuned', base_model: 'default/llama' }]);
    vi.mocked(modelsListAdapters).mockRejectedValue(new Error('adapters down'));
    const results = await find('fine-tuned').search('default', '', signal);
    expect(results.map((r) => r.name)).toEqual(['tuned']);
  });

  it('fails when both requests fail', async () => {
    vi.mocked(modelsListModels).mockRejectedValue(new Error('models down'));
    vi.mocked(modelsListAdapters).mockRejectedValue(new Error('adapters down'));
    await expect(find('fine-tuned').search('default', '', signal)).rejects.toThrow('models down');
  });

  it('lists every model in Model Catalog when Customizer is off', async () => {
    env.customizerEnabled = false;
    vi.resetModules();
    const { RESOURCE_TYPES: types } =
      await import('@studio/components/CommandPalette/useResourceSearch');
    const { modelsListModels: listModels } = await import('@nemo/sdk/generated/platform/models');
    vi.mocked(listModels).mockResolvedValue({
      data: [{ name: 'llama' }, { name: 'tuned', base_model: 'default/llama' }],
    } as never);

    expect(types.map((type) => type.key)).not.toContain('fine-tuned');
    const models = types.find((type) => type.key === 'models')!;
    expect(models.label).toBe('Models');
    const results = await models.search('default', 'l', signal);
    expect(results.map((r) => r.path)).toEqual([
      '/workspaces/default/base-models/llama',
      '/workspaces/default/base-models/tuned',
    ]);
    expect(JSON.parse(vi.mocked(listModels).mock.calls[0][1]!.filter as unknown as string)).toEqual(
      { name: { $like: 'l' } }
    );
  });
});
