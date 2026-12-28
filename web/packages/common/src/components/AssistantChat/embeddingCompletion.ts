// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ChatCompletion, CreateEmbeddingResponse } from 'openai/resources/index.mjs';

const PREVIEW_VALUES = 4;

const describeEmbedding = ({ data, usage }: CreateEmbeddingResponse): string => {
  const vector = data[0]?.embedding;
  if (!vector?.length) {
    return '';
  }
  const tokens = usage?.prompt_tokens ? ` from ${usage.prompt_tokens} input tokens` : '';
  const values = vector.slice(0, PREVIEW_VALUES).map((value) => value.toFixed(6));
  const preview = [...values, ...(vector.length > PREVIEW_VALUES ? ['...'] : [])].join(', ');
  return `**${vector.length}-dimension embedding**${tokens}\n\n\`\`\`text\n[${preview}]\n\`\`\``;
};

export const toEmbeddingCompletion = (response: CreateEmbeddingResponse): ChatCompletion => ({
  id: '',
  object: 'chat.completion',
  created: 0,
  model: response.model,
  choices: [
    {
      index: 0,
      message: { role: 'assistant', content: describeEmbedding(response), refusal: null },
      finish_reason: 'stop',
      logprobs: null,
    },
  ],
});
