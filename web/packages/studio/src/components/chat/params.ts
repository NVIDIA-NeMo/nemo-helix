// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  FieldMetadata,
  InferenceParameterField,
} from '@nemo/common/src/components/ModelSelectV2/InferenceParameters';
import { modelMaxTokensLimit } from '@nemo/common/src/utils/models';
import type { InferenceParams, ModelMetadata } from '@nemo/sdk/generated/platform/schema';

/** The chat runtime only puts temperature and max_tokens on the wire, so only those are offered. */
export const CHAT_INFERENCE_PARAM_FIELDS = [
  'temperature',
  'max_tokens',
] as const satisfies readonly InferenceParameterField[];

type ChatParamMetadata = Record<
  (typeof CHAT_INFERENCE_PARAM_FIELDS)[number],
  Partial<FieldMetadata> & Pick<FieldMetadata, 'default'>
>;

/** Max Tokens ceiling for a model that reports no output limit. */
const DEFAULT_MAX_TOKENS_CEILING = 4096;

/** Chat's bounds differ from the shared ones: greedy decoding (0) is allowed, tokens move by 32. */
export const CHAT_INFERENCE_PARAM_METADATA: ChatParamMetadata = {
  temperature: { min: 0, max: 2, step: 0.05, default: 0.7 },
  max_tokens: { min: 32, max: DEFAULT_MAX_TOKENS_CEILING, step: 32, default: 512 },
};

/** The params a chat surface starts from, and resets to, given its metadata. */
export const chatParamDefaults = (metadata: ChatParamMetadata): InferenceParams => ({
  temperature: metadata.temperature.default,
  max_tokens: metadata.max_tokens.default,
});

export const DEFAULT_CHAT_INFERENCE_PARAMS = chatParamDefaults(CHAT_INFERENCE_PARAM_METADATA);

/** Chat's bounds for a surface that starts at its own max_tokens, so reset returns there too. */
export const chatParamMetadataWithMaxTokens = (maxTokens: number): ChatParamMetadata => ({
  ...CHAT_INFERENCE_PARAM_METADATA,
  max_tokens: { ...CHAT_INFERENCE_PARAM_METADATA.max_tokens, default: maxTokens },
});

/** The Max Tokens ceiling for a model, with chat's usual ceiling for one that reports no output limit. */
export const chatMaxTokensLimit = (metadata: ModelMetadata | null | undefined): number =>
  modelMaxTokensLimit(metadata, DEFAULT_MAX_TOKENS_CEILING);

/** Chat's bounds with Max Tokens capped at what the model can generate. */
export const chatParamMetadataForModel = (maxTokensLimit: number): ChatParamMetadata => ({
  ...CHAT_INFERENCE_PARAM_METADATA,
  max_tokens: {
    ...CHAT_INFERENCE_PARAM_METADATA.max_tokens,
    max: maxTokensLimit,
    default: Math.min(CHAT_INFERENCE_PARAM_METADATA.max_tokens.default, maxTokensLimit),
  },
});

/** Params with max_tokens lowered to the cap, for a value chosen before switching to a smaller model. */
export const capMaxTokens = (params: InferenceParams, maxTokens: number): InferenceParams => {
  if (params.max_tokens === undefined || params.max_tokens <= maxTokens) {
    return params;
  }
  return { ...params, max_tokens: maxTokens };
};

/**
 * Apply params over the current ones, skipping any left unset (a null in a saved prompt): chat keeps
 * sending the last value rather than dropping the param or sending null.
 */
export const mergeChatParams = (
  previous: InferenceParams,
  next: Partial<InferenceParams>
): InferenceParams => ({
  ...previous,
  ...Object.fromEntries(Object.entries(next).filter(([, value]) => value != null)),
});
