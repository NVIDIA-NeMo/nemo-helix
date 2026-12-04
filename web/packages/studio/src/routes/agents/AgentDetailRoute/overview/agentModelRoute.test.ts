// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelProvider } from '@nemo/sdk/generated/platform/schema/ModelProvider';
import {
  buildServedModelEntities,
  getAgentModelRoute,
  getModelEntityCandidates,
} from '@studio/routes/agents/AgentDetailRoute/overview/agentModelRoute';

const provider = (served: { served_model_name: string; model_entity_id: string }[]) =>
  ({ served_models: served }) as ModelProvider;

describe('buildServedModelEntities', () => {
  it('maps each served model name to the first model entity that serves it', () => {
    const entities = buildServedModelEntities([
      provider([
        { served_model_name: 'nvidia/nemotron', model_entity_id: 'default/nvidia-nemotron' },
      ]),
      provider([
        { served_model_name: 'nvidia/nemotron', model_entity_id: 'other/nvidia-nemotron' },
      ]),
    ]);

    expect(entities.get('nvidia/nemotron')).toBe('default/nvidia-nemotron');
  });
});

describe('getModelEntityCandidates', () => {
  it('checks a bare name in the agent workspace and then the default workspace', () => {
    expect(getModelEntityCandidates('nvidia-nemotron-nano', 'ws')).toEqual([
      { workspace: 'ws', name: 'nvidia-nemotron-nano' },
      { workspace: 'default', name: 'nvidia-nemotron-nano' },
    ]);
  });

  it('checks a bare name only once in the default workspace', () => {
    expect(getModelEntityCandidates('nvidia-nemotron-nano', 'default')).toEqual([
      { workspace: 'default', name: 'nvidia-nemotron-nano' },
    ]);
  });

  it('treats a single-slash name as a workspace-qualified entity', () => {
    expect(getModelEntityCandidates('team/model', 'ws')).toEqual([
      { workspace: 'team', name: 'model' },
    ]);
  });

  it('checks no entity for a name with more than one slash', () => {
    expect(getModelEntityCandidates('org/nvidia/nemotron', 'ws')).toEqual([]);
  });
});

describe('getAgentModelRoute', () => {
  const served = new Map([
    ['nvidia/nemotron-3-ultra-550b-a55b', 'default/nvidia-nemotron-3-ultra-550b-a55b'],
    ['meta/llama-3.2-1b-instruct', 'team/meta-llama-3-2-1b-instruct'],
    ['gpt-4o', 'default/openai-gpt-4o'],
  ]);
  const existing = new Set([
    'ws/nvidia-nemotron-nano',
    'default/nvidia-nemotron-super',
    'team/custom-model',
  ]);

  it('links a bare model name that exists in the agent workspace', () => {
    expect(getAgentModelRoute('nvidia-nemotron-nano', 'ws', served, existing)).toBe(
      '/workspaces/ws/base-models/nvidia-nemotron-nano'
    );
  });

  it('links a bare model name that exists in the default workspace in the agent workspace', () => {
    expect(getAgentModelRoute('nvidia-nemotron-super', 'ws', served, existing)).toBe(
      '/workspaces/ws/base-models/nvidia-nemotron-super'
    );
  });

  it('drops the agent workspace prefix from a qualified model name', () => {
    expect(getAgentModelRoute('ws/nvidia-nemotron-nano', 'ws', served, existing)).toBe(
      '/workspaces/ws/base-models/nvidia-nemotron-nano'
    );
  });

  it('links a default-workspace entity ref in the agent workspace', () => {
    expect(getAgentModelRoute('default/nvidia-nemotron-super', 'ws', served, existing)).toBe(
      '/workspaces/ws/base-models/nvidia-nemotron-super'
    );
  });

  it('links an entity ref in another workspace to that workspace', () => {
    expect(getAgentModelRoute('team/custom-model', 'ws', served, existing)).toBe(
      '/workspaces/team/base-models/custom-model'
    );
  });

  it('links a bare served model name to the model that serves it', () => {
    expect(getAgentModelRoute('gpt-4o', 'ws', served, existing)).toBe(
      '/workspaces/ws/base-models/openai-gpt-4o'
    );
  });

  it('returns no route for a bare model name with no entity and no provider', () => {
    expect(getAgentModelRoute('unknown-model', 'ws', served, existing)).toBeUndefined();
  });

  it('links a provider model id served from the default workspace in the agent workspace', () => {
    expect(getAgentModelRoute('nvidia/nemotron-3-ultra-550b-a55b', 'ws', served, existing)).toBe(
      '/workspaces/ws/base-models/nvidia-nemotron-3-ultra-550b-a55b'
    );
  });

  it('links a workspace-prefixed provider model id to the model that serves it', () => {
    expect(getAgentModelRoute('ws/nvidia/nemotron-3-ultra-550b-a55b', 'ws', served, existing)).toBe(
      '/workspaces/ws/base-models/nvidia-nemotron-3-ultra-550b-a55b'
    );
  });

  it('links a provider model id served from another workspace in that workspace', () => {
    expect(getAgentModelRoute('meta/llama-3.2-1b-instruct', 'ws', served, existing)).toBe(
      '/workspaces/team/base-models/meta-llama-3-2-1b-instruct'
    );
  });

  it('returns no route for a provider model id no provider serves', () => {
    expect(getAgentModelRoute('openai/gpt-5', 'ws', served, existing)).toBeUndefined();
  });
});
