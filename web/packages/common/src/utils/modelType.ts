// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { ModelCapability } from '@nemo/sdk/generated/platform/schema/ModelCapability';

export type ModelType = 'chat' | 'embedding' | 'reranking';

interface ModelTypeTraits {
  label: string;
  generatesText: boolean;
  promptHint?: string;
  unsupportedReason?: string;
}

export const MODEL_TYPE_TRAITS: Record<ModelType, ModelTypeTraits> = {
  chat: { label: 'Chat', generatesText: true },
  embedding: {
    label: 'Embedding',
    generatesText: false,
    promptHint: 'Send text to see its embedding.',
  },
  reranking: {
    label: 'Reranker',
    generatesText: false,
    unsupportedReason:
      'This is a reranking model. It scores passages against a query, so it cannot be chatted with.',
  },
};

export const getModelType = ({
  name,
  spec,
  metadata,
}: Pick<ModelEntity, 'name' | 'spec' | 'metadata'>): ModelType => {
  const capabilities = metadata?.capabilities ?? [];
  if (spec?.head_type === 'cross_encoder' || capabilities.includes(ModelCapability.reranking)) {
    return 'reranking';
  }
  if (
    spec?.head_type === 'embedding' ||
    spec?.is_embedding_model ||
    capabilities.includes(ModelCapability.embedding)
  ) {
    return 'embedding';
  }
  if (spec?.head_type === 'causal_lm' || spec?.is_chat || capabilities.length > 0) {
    return 'chat';
  }
  if (/rerank/i.test(name)) {
    return 'reranking';
  }
  if (/embed/i.test(name)) {
    return 'embedding';
  }
  return 'chat';
};
