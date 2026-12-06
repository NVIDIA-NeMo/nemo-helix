// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getEntityReference } from '@nemo/common/src/namedEntity';
import type { ModelEntity, ModelProvider } from '@nemo/sdk/generated/platform/schema';
import { ModelCapability } from '@nemo/sdk/generated/platform/schema/ModelCapability';
import { ModelModality } from '@nemo/sdk/generated/platform/schema/ModelModality';
import { NER_DETECTOR_PATTERNS } from '@studio/routes/AnonymizerBuilderRoute/constants';

export interface ServedModelOption {
  readonly modelEntityId: string;
  readonly provider: string;
  readonly servedModelName: string;
}

export const servedModelOptions = (providers: readonly ModelProvider[]): ServedModelOption[] =>
  providers.flatMap((provider) => {
    const providerRef = getEntityReference(provider);
    return (provider.served_models ?? []).map(({ model_entity_id, served_model_name }) => ({
      modelEntityId: model_entity_id,
      provider: providerRef,
      servedModelName: served_model_name,
    }));
  });

const NON_CHAT_CAPABILITIES: readonly ModelCapability[] = [
  ModelCapability.embedding,
  ModelCapability.reranking,
];

// Embedding, image and speech models often carry no or wrong metadata, so their names are the only signal.
const NON_CHAT_NAME_PATTERNS: readonly RegExp[] = [
  ...NER_DETECTOR_PATTERNS,
  /embed/i,
  /rerank/i,
  /flux/i,
  /image/i,
  /\btts\b/i,
];

const hasNonChatCapability = (model: ModelEntity): boolean =>
  Boolean(
    model.metadata?.capabilities?.some((capability) => NON_CHAT_CAPABILITIES.includes(capability))
  );

const lacksTextOutput = (model: ModelEntity): boolean => {
  const outputs = model.metadata?.output_modalities ?? [];
  return outputs.length > 0 && !outputs.includes(ModelModality.text);
};

export const isKnownNonChatModel = (model: ModelEntity): boolean =>
  hasNonChatCapability(model) ||
  lacksTextOutput(model) ||
  NON_CHAT_NAME_PATTERNS.some((pattern) => pattern.test(model.name));
