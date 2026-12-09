// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  AGENT_SOURCE_LABEL_KEY,
  AgentSource,
  agentSource,
  agentSourceLabels,
} from '@studio/api/agents/agentSource';

const CONFIG = { name: 'calc' };

describe('agentSource', () => {
  it.each([
    AgentSource.Upload,
    AgentSource.GitHub,
    AgentSource.Git,
    AgentSource.Traces,
    AgentSource.Clone,
    AgentSource.Optimization,
  ])('reads the %s source label', (source) => {
    expect(agentSource({ labels: { [AGENT_SOURCE_LABEL_KEY]: source }, config: CONFIG })).toBe(
      source
    );
  });

  it('prefers the label over the empty-config guess', () => {
    expect(
      agentSource({ labels: { [AGENT_SOURCE_LABEL_KEY]: AgentSource.GitHub }, config: {} })
    ).toBe(AgentSource.GitHub);
  });

  it('treats a plugin-managed agent as plugin-managed', () => {
    expect(agentSource({ plugin_managed_agent: { type: 'compass.analyst' } })).toBe(
      AgentSource.PluginManaged
    );
  });

  it('guesses traces for an unlabelled agent with no config', () => {
    expect(agentSource({ config: {} })).toBe(AgentSource.Traces);
    expect(agentSource({})).toBe(AgentSource.Traces);
  });

  it('falls back when the label holds a value Studio does not record', () => {
    expect(agentSource({ labels: { [AGENT_SOURCE_LABEL_KEY]: 'cli' }, config: {} })).toBe(
      AgentSource.Traces
    );
    expect(
      agentSource({
        labels: { [AGENT_SOURCE_LABEL_KEY]: AgentSource.PluginManaged },
        config: CONFIG,
      })
    ).toBeUndefined();
  });

  it('is unknown for an unlabelled agent with a config', () => {
    expect(agentSource({ config: CONFIG, labels: { team: 'support' } })).toBeUndefined();
  });
});

describe('agentSourceLabels', () => {
  it('records a source Studio registers from', () => {
    expect(agentSourceLabels(AgentSource.Upload)).toEqual({ [AGENT_SOURCE_LABEL_KEY]: 'upload' });
  });

  it('records nothing for plugin-managed or unknown agents', () => {
    expect(agentSourceLabels(AgentSource.PluginManaged)).toBeUndefined();
    expect(agentSourceLabels(undefined)).toBeUndefined();
  });
});
