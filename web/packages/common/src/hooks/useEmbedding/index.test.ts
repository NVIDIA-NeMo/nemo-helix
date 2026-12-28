// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { createEmbedding } from '@nemo/common/src/hooks/useEmbedding';
import { platformFetch } from '@nemo/sdk/src/utils/platformRequest';

vi.mock('@nemo/sdk/src/utils/platformRequest', () => ({ platformFetch: vi.fn() }));

const reply = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });

const embedded = () => reply({ data: [{ index: 0, embedding: [0.1, 0.2] }] });

const embed = () =>
  createEmbedding({
    model: 'nv-embed-v1',
    workspace: 'default',
    input: 'hello',
    accessToken: 'test-token',
  });

const sentBodies = () =>
  vi.mocked(platformFetch).mock.calls.map(([, init]) => JSON.parse(String(init?.body)));

const body = { model: 'nv-embed-v1', input: 'hello', encoding_format: 'float' };

describe('createEmbedding', () => {
  beforeEach(() => {
    vi.mocked(platformFetch).mockReset();
  });

  it("posts the input as a query to the model's embeddings endpoint", async () => {
    vi.mocked(platformFetch).mockResolvedValueOnce(embedded());

    const result = await embed();

    expect(String(vi.mocked(platformFetch).mock.calls[0][0])).toMatch(
      /\/workspaces\/default\/model\/nv-embed-v1\/-\/v1\/embeddings$/
    );
    expect(sentBodies()).toEqual([{ ...body, input_type: 'query' }]);
    expect(result.data[0].embedding).toEqual([0.1, 0.2]);
  });

  it('retries without input_type when the model rejects the request', async () => {
    vi.mocked(platformFetch)
      .mockResolvedValueOnce(reply({ error: { message: 'Unknown field input_type' } }, 400))
      .mockResolvedValueOnce(embedded());

    const result = await embed();

    expect(sentBodies()).toEqual([{ ...body, input_type: 'query' }, body]);
    expect(result.data[0].embedding).toEqual([0.1, 0.2]);
  });

  it('reports the first error when the retry fails too', async () => {
    vi.mocked(platformFetch)
      .mockResolvedValueOnce(reply({ error: { message: 'Input is too long' } }, 400))
      .mockResolvedValueOnce(reply({ error: { message: 'input_type is required' } }, 400));

    await expect(embed()).rejects.toThrow('Input is too long');
  });

  it('does not retry other errors', async () => {
    vi.mocked(platformFetch).mockResolvedValueOnce(reply({ error: { message: 'Not found' } }, 404));

    await expect(embed()).rejects.toThrow('Not found');
    expect(platformFetch).toHaveBeenCalledTimes(1);
  });
});
