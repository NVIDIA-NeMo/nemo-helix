// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { parametersToString } from '@nemo/common/src/components/ModelDetailsTooltip/utils';
import type { StatTileDiagnosticProps } from '@nemo/common/src/components/StatTile';
import { formatFinetuningType, kebabCaseToTitleCase } from '@nemo/common/src/utils/formatters';
import type {
  Adapter,
  InferenceParams,
  ModelEntity,
  ModelSpec,
} from '@nemo/sdk/generated/platform/schema';

export type DetailValue = string | number | boolean | null | undefined;

export interface DetailField {
  label: string;
  value: DetailValue;
  /** An ISO string, shown as relative time with the full date on hover. */
  kind?: 'timestamp';
  /** Cut with an ellipsis instead of wrapping, for values like an email address. */
  truncate?: boolean;
}

export type DetailTile = Pick<StatTileDiagnosticProps, 'label' | 'value' | 'trailingLabel'>;

export const hasDetailValue = (value: DetailValue) => value != null && value !== '';

const formatCount = (count: number | undefined) =>
  count ? parametersToString(count, { format: 'short' }) : undefined;

const getModelType = (spec: ModelSpec | undefined) => {
  if (spec?.is_embedding_model || spec?.head_type === 'embedding') {
    return 'Embedding';
  }
  if (spec?.head_type === 'cross_encoder') {
    return 'Reranker';
  }
  if (spec?.is_chat) {
    return 'Chat';
  }
  if (spec?.head_type === 'causal_lm') {
    return 'Text Generation';
  }
  return undefined;
};

/** What kind of model this is and its size. */
export const getModelSpecFields = (model: ModelEntity): DetailField[] => {
  const spec = model.spec;
  const contextSize = formatCount(spec?.context_size);
  const maxOutput = model.metadata?.max_output_tokens;
  return [
    { label: 'Model Type', value: getModelType(spec) },
    { label: 'Family', value: spec?.family ? kebabCaseToTitleCase(spec.family) : undefined },
    { label: 'Parameters', value: formatCount(spec?.base_num_parameters) },
    { label: 'Context Size', value: contextSize && `${contextSize} tokens` },
    { label: 'Max Output', value: maxOutput && `${maxOutput.toLocaleString()} tokens` },
    { label: 'Precision', value: spec?.precision?.toUpperCase() },
  ];
};

/** Serving features: tool calling, and the remote-code flag when it is set. */
export const getModelFeatureFields = (model: ModelEntity): DetailField[] => {
  const toolCalling = model.spec?.tool_call_config;
  return [
    {
      label: 'Tool Calling',
      value: toolCalling && (toolCalling.tool_call_parser ?? 'Supported'),
    },
    // Only worth calling out when set: it lets the model run code from its repository.
    { label: 'Trust Remote Code', value: model.trust_remote_code || undefined },
  ];
};

/** What starting a fine-tune from this model takes. */
export const getFinetuningFields = (model: ModelEntity): DetailField[] => [
  { label: 'Min GPUs to Fine-tune', value: model.spec?.minimum_gpus_all_weights },
  { label: 'Min GPUs for LoRA', value: model.spec?.minimum_gpus_lora },
  { label: 'Checkpoint', value: model.spec?.checkpoint_model_name },
];

export const getModelProvenanceFields = (model: ModelEntity): DetailField[] => {
  const createdBy = model.ownership?.created_by;
  return [
    { label: 'Created', value: model.created_at, kind: 'timestamp' },
    {
      label: 'Created by',
      value: typeof createdBy === 'string' ? createdBy : undefined,
      truncate: true,
    },
  ];
};

export const getAdapterSpecFields = (adapter: Adapter): DetailField[] => [
  { label: 'Type', value: formatFinetuningType(adapter.finetuning_type) },
  { label: 'LoRA Rank', value: adapter.lora_config?.rank },
  { label: 'LoRA Alpha', value: adapter.lora_config?.alpha },
  { label: 'Enabled', value: adapter.enabled },
];

export const getAdapterProvenanceFields = (adapter: Adapter): DetailField[] => [
  { label: 'Created', value: adapter.created_at, kind: 'timestamp' },
  { label: 'Updated', value: adapter.updated_at, kind: 'timestamp' },
];

export const getArchitectureFields = (spec: ModelSpec): DetailField[] => [
  { label: 'Layers', value: spec.num_layers },
  { label: 'Hidden Size', value: spec.hidden_size },
  { label: 'Attention Heads', value: spec.num_attention_heads },
  { label: 'FFN Hidden Size', value: spec.ffn_hidden_size },
  { label: 'KV Heads', value: spec.num_kv_heads },
  { label: 'Vocabulary Size', value: spec.vocab_size },
  { label: 'Tied Embeddings', value: spec.tied_embeddings },
  { label: 'Gated MLP', value: spec.gated_mlp },
  { label: 'Experts', value: spec.moe_config?.num_experts },
  { label: 'Experts per Token', value: spec.moe_config?.num_experts_per_tok },
  { label: 'Shared Experts', value: spec.moe_config?.num_shared_experts },
];

/** The sampling defaults applied when a request doesn't set its own. */
export const getInferenceDefaultFields = (params: InferenceParams | undefined): DetailField[] => [
  { label: 'Temperature', value: params?.temperature },
  { label: 'Top P', value: params?.top_p },
  { label: 'Max Tokens', value: params?.max_completion_tokens ?? params?.max_tokens },
  { label: 'Stop Sequences', value: params?.stop?.join(', ') },
];
