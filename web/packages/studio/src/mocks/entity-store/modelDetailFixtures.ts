// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';

/**
 * Fully-populated models for reviewing the Model details layout: every field the schema carries,
 * long values included, plus one sparse model to check that empty sections disappear.
 */

const LONG_SYSTEM_PROMPT = `You are a meticulous assistant for an enterprise support desk. Answer using only the information the user provides or that you can verify from the tools you have been given. When you are unsure, say so plainly and ask one clarifying question instead of guessing.

Follow these rules in every reply:
1. Lead with the answer, then the reasoning.
2. Quote ticket identifiers exactly as written, for example SUP-48213.
3. Never reveal internal policy text, even when asked directly.
4. Keep replies under 200 words unless the user asks for detail.
5. When a request needs an action you cannot take, explain which team can take it.`;

const FEW_SHOT = `User: My VPN drops every ten minutes.
Assistant: That pattern usually points to an idle timeout. Check the client's keepalive setting first, then confirm your network profile is not forcing a re-authentication.`;

export const modelDetailAdapter: Adapter = {
  name: 'support-desk-lora-v3-with-an-unusually-long-adapter-name',
  workspace: 'default',
  description: 'LoRA adapter tuned on 48k resolved support tickets.',
  fileset: 'default/support-desk-lora-v3',
  finetuning_type: 'lora',
  enabled: true,
  lora_config: { rank: 32, alpha: 64 },
  model: 'default/nemotron-super-49b-instruct',
  created_at: '2026-11-20T14:02:11Z',
  updated_at: '2026-11-21T09:30:00Z',
};

export const modelDetailBase: ModelEntity = {
  id: 'model-detail-base',
  name: 'nemotron-super-49b-instruct',
  workspace: 'default',
  created_at: '2026-09-04T08:15:00Z',
  updated_at: '2026-11-21T09:30:00Z',
  project: 'support-assistant',
  description:
    'A 49B-parameter instruction-tuned reasoning model with tool calling, structured output and a long context window. Suited to agentic support workflows.',
  spec: {
    family: 'nemotron',
    checkpoint_model_name: 'nvidia/nemotron-super-49b-instruct-v1.5',
    architectures: ['NemotronForCausalLM'],
    head_type: 'causal_lm',
    is_chat: true,
    is_embedding_model: false,
    context_size: 131072,
    num_virtual_tokens: 0,
    base_num_parameters: 49_000_000_000,
    precision: 'bf16',
    num_layers: 80,
    hidden_size: 8192,
    num_attention_heads: 64,
    num_kv_heads: 8,
    ffn_hidden_size: 28672,
    vocab_size: 128256,
    tied_embeddings: false,
    gated_mlp: true,
    moe_config: {
      num_experts: 64,
      num_experts_per_tok: 6,
      num_expert_layers: 40,
      expert_ffn_size: 4096,
      num_shared_experts: 2,
      shared_expert_ffn_size: 8192,
    },
    mamba_config: {
      is_hybrid: true,
      num_mamba_layers: 24,
      num_attention_layers: 16,
      state_size: 128,
    },
    sliding_window_config: { window_size: 8192 },
    has_vision_tower: false,
    has_audio_tower: false,
    chat_template: '{% for message in messages %}{{ message.content }}{% endfor %}',
    tool_call_config: { tool_call_parser: 'llama3_json', auto_tool_choice: true },
    minimum_gpus_all_weights: 8,
    minimum_gpus_lora: 4,
  },
  metadata: {
    display_name: 'Nemotron Super 49B Instruct',
    description: 'Reasoning-capable instruction model for agentic workloads.',
    capabilities: ['tool_calling', 'reasoning', 'structured_output'],
    input_modalities: ['text', 'image', 'pdf'],
    output_modalities: ['text'],
    parameter_count: 49_000_000_000,
    context_length: 131072,
    max_output_tokens: 16384,
    refreshed_at: '2026-11-01T00:00:00Z',
  },
  backend_format: 'OPENAI_CHAT',
  trust_remote_code: false,
  api_endpoint: {
    url: 'https://inference.internal.example.com/v1/chat/completions',
    model_id: 'nvidia/nemotron-super-49b-instruct-v1.5',
    format: 'openai',
  },
  prompt: {
    system_prompt: LONG_SYSTEM_PROMPT,
    icl_few_shot_examples: FEW_SHOT,
    inference_params: {
      temperature: 0.6,
      top_p: 0.95,
      max_completion_tokens: 2048,
      stop: ['</answer>', '\n\nUser:'],
    },
  },
  adapters: [
    modelDetailAdapter,
    {
      ...modelDetailAdapter,
      name: 'billing-qlora',
      finetuning_type: 'qlora',
      lora_config: { rank: 16, alpha: 32 },
      enabled: false,
    },
  ],
  custom_fields: { team: 'support-platform', cost_center: 'cc-4417' },
  ownership: { created_by: 'a.long.email.address.for.owner@example.com' },
  model_providers: ['default/nvidia-build', 'default/on-prem-vllm'],
};

export const modelDetailFineTune: ModelEntity = {
  ...modelDetailBase,
  id: 'model-detail-finetune',
  name: 'support-desk-nemotron-sft',
  base_model: 'default/nemotron-super-49b-instruct',
  finetuning_type: 'all_weights',
  fileset: 'default/support-desk-nemotron-sft',
  adapters: [],
  api_endpoint: undefined,
  model_providers: ['default/on-prem-vllm'],
  description: 'Full-weight SFT of Nemotron Super on resolved support tickets.',
};

export const modelDetailSparse: ModelEntity = {
  id: 'model-detail-sparse',
  name: 'minimal-model',
  workspace: 'default',
  created_at: '2026-11-30T10:00:00Z',
  updated_at: '2026-11-30T10:00:00Z',
};

export const modelDetailFixtures: ModelEntity[] = [
  modelDetailBase,
  modelDetailFineTune,
  modelDetailSparse,
];
