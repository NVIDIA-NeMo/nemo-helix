// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { createEmbedding } from '@nemo/common/src/hooks/useEmbedding';
import { platformFetch } from '@nemo/sdk/src/utils/platformRequest';

vi.mock('@nemo/sdk/src/utils/platformRequest', () => ({ platformFetch: vi.fn() }));

describe('createEmbedding', () => {
  it("posts the input to the model's embeddings endpoint", async () => {
    vi.mocked(platformFetch).mockResolvedValue(
      new Response(JSON.stringify({ data: [{ index: 0, embedding: [0.1, 0.2] }] }), {
        headers: { 'content-type': 'application/json' },
      })
    );

    const result = await createEmbedding({
      model: 'nv-embed-v1',
      workspace: 'default',
      input: 'hello',
      accessToken: 'test-token',
    });

    const [url, init] = vi.mocked(platformFetch).mock.calls[0];
    expect(String(url)).toMatch(/\/workspaces\/default\/model\/nv-embed-v1\/-\/v1\/embeddings$/);
    expect(JSON.parse(String(init?.body))).toEqual({
      model: 'nv-embed-v1',
      input: 'hello',
      encoding_format: 'float',
    });
    expect(result.data[0].embedding).toEqual([0.1, 0.2]);
  });
});
