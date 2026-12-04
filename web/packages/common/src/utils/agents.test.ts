// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type AgentConfig,
  getAgentGatewayModels,
  getAgentModelNames,
} from '@nemo/common/src/utils/agents';

describe('getAgentModelNames', () => {
  it('reads NAT workflow llms', () => {
    expect(
      getAgentModelNames({
        llms: { llm: { _type: 'openai', model_name: 'nvidia-llama-3-3-nemotron-super-49b-v1' } },
      })
    ).toEqual(['nvidia-llama-3-3-nemotron-super-49b-v1']);
  });

  it('reads nemo-agents-spec-v1 models and harness models', () => {
    expect(
      getAgentModelNames({
        models: { default: { provider: 'nvidia', model: 'nvidia-nemotron-3-nano-30b-a3b' } },
        harnesses: { deepagents: { kind: 'deepagents', model: { model: 'nvidia-judge-model' } } },
      })
    ).toEqual(['nvidia-nemotron-3-nano-30b-a3b', 'nvidia-judge-model']);
  });

  it('deduplicates repeated model names', () => {
    expect(
      getAgentModelNames({
        llms: {
          a: { _type: 'openai', model_name: 'shared' },
          b: { _type: 'openai', model_name: 'shared' },
        },
        models: { default: { model: 'shared' } },
      })
    ).toEqual(['shared']);
  });

  it('returns an empty list for a missing or model-less config', () => {
    expect(getAgentModelNames(undefined)).toEqual([]);
    expect(getAgentModelNames({ models: { default: { provider: 'nvidia' } } })).toEqual([]);
  });
});

describe('getAgentGatewayModels', () => {
  const igw = 'http://localhost:8080/apis/inference-gateway/v2/workspaces';

  it('skips model fields that are not strings, as hand-written YAML can produce', () => {
    expect(
      getAgentGatewayModels({
        models: {
          numbered: { model: 123, base_url: `${igw}/default/openai/-/v1` },
          listed: { model: 'llama', base_url: [`${igw}/default/openai/-/v1`] },
          fine: { model: 'qwen', base_url: `${igw}/default/openai/-/v1` },
        },
      } as unknown as AgentConfig)
    ).toEqual(['default/qwen']);
  });

  it('reads the VirtualModel from the openai route body and the model route path', () => {
    expect(
      getAgentGatewayModels({
        models: { default: { model: 'nvidia-llama', base_url: `${igw}/default/openai/-/v1` } },
        harnesses: {
          main: { model: { model: 'ignored', base_url: `${igw}/team/model/qwen/-/v1` } },
        },
      })
    ).toEqual(['default/nvidia-llama', 'team/qwen']);
  });

  it('keeps a model that already names its workspace, and reads the legacy settings.base_url', () => {
    expect(
      getAgentGatewayModels({
        models: {
          default: { model: 'shared/llama', settings: { base_url: `${igw}/default/openai/-/v1` } },
        },
      })
    ).toEqual(['shared/llama']);
  });

  it('resolves an adapter composite to its base model', () => {
    expect(
      getAgentGatewayModels({
        models: {
          a: { model: 'llama&adapters/default/lora', base_url: `${igw}/default/openai/-/v1` },
          b: {
            model: 'shared/llama&adapters/default/lora',
            base_url: `${igw}/default/openai/-/v1`,
          },
        },
      })
    ).toEqual(['default/llama', 'shared/llama']);
  });

  it('skips models that call other hosts or name no model, and dedupes', () => {
    const shared = { model: 'llama', base_url: `${igw}/default/openai/-/v1` };
    expect(
      getAgentGatewayModels({
        models: {
          a: shared,
          b: shared,
          external: { model: 'gpt', base_url: 'https://api.openai.com/v1' },
          unnamed: { base_url: `${igw}/default/openai/-/v1` },
          none: { model: 'local' },
        },
      })
    ).toEqual(['default/llama']);
  });
});
