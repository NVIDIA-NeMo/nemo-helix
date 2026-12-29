// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getModelType } from '@nemo/common/src/utils/modelType';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';

const spec = (head_type: string) => ({ head_type }) as ModelEntity['spec'];

describe('getModelType', () => {
  it.each([
    ['head type', { name: 'bge-m3', spec: spec('embedding') }, 'embedding'],
    ['capability', { name: 'bge-m3', metadata: { capabilities: ['embedding'] } }, 'embedding'],
    ['name', { name: 'nvidia-nv-embedqa-e5-v5' }, 'embedding'],
    ['name with an unknown head type', { name: 'nv-embed-v1', spec: spec('unknown') }, 'embedding'],
    ['cross-encoder head type', { name: 'ms-marco', spec: spec('cross_encoder') }, 'reranking'],
    ['reranker name', { name: 'llama-embed-rerank-1b' }, 'reranking'],
    ['causal LM despite its name', { name: 'embed-chat', spec: spec('causal_lm') }, 'chat'],
    [
      'chat capability despite its name',
      { name: 'embed-chat', metadata: { capabilities: ['tool_calling'] } },
      'chat',
    ],
    [
      'chat spec despite its name',
      { name: 'rerank-assistant', spec: { head_type: 'unknown', is_chat: true } },
      'chat',
    ],
    [
      'embedding spec despite a chat template',
      { name: 'qwen3', spec: { is_embedding_model: true, is_chat: true } },
      'embedding',
    ],
    ['ordinary name', { name: 'llama-70b' }, 'chat'],
  ] as [string, Pick<ModelEntity, 'name' | 'spec' | 'metadata'>, string][])(
    'resolves by %s',
    (_, model, type) => {
      expect(getModelType(model)).toBe(type);
    }
  );
});
