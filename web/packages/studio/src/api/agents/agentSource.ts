// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import type { AgentLabels } from '@nemo/sdk/generated/agents/schema/AgentLabels';
import { hasAgentConfig } from '@studio/api/agents/hasAgentConfig';

export const AGENT_SOURCE_LABEL_KEY = 'nemo/source';

export const AgentSource = {
  Upload: 'upload',
  GitHub: 'github',
  Git: 'git',
  Traces: 'traces',
  Clone: 'clone',
  Optimization: 'optimization',
  PluginManaged: 'plugin-managed',
} as const;

export type AgentSource = (typeof AgentSource)[keyof typeof AgentSource];

export type RecordedAgentSource = Exclude<AgentSource, typeof AgentSource.PluginManaged>;

export const AGENT_SOURCE_LABELS: Record<AgentSource, string> = {
  [AgentSource.Upload]: 'Code upload',
  [AgentSource.GitHub]: 'GitHub',
  [AgentSource.Git]: 'Git',
  [AgentSource.Traces]: 'Traces',
  [AgentSource.Clone]: 'Clone',
  [AgentSource.Optimization]: 'Optimization',
  [AgentSource.PluginManaged]: 'Plugin-managed',
};

const RECORDED_SOURCES: ReadonlySet<string> = new Set<RecordedAgentSource>([
  AgentSource.Upload,
  AgentSource.GitHub,
  AgentSource.Git,
  AgentSource.Traces,
  AgentSource.Clone,
  AgentSource.Optimization,
]);

const isRecordedSource = (value: string | undefined): value is RecordedAgentSource =>
  value !== undefined && RECORDED_SOURCES.has(value);

export const agentSource = (
  agent: Pick<Agent, 'labels' | 'config' | 'plugin_managed_agent'>
): AgentSource | undefined => {
  const labelled = agent.labels?.[AGENT_SOURCE_LABEL_KEY];
  if (isRecordedSource(labelled)) {
    return labelled;
  }
  if (agent.plugin_managed_agent) {
    return AgentSource.PluginManaged;
  }
  if (!hasAgentConfig(agent.config)) {
    return AgentSource.Traces;
  }
  return undefined;
};

export const agentSourceLabels = (source: AgentSource | undefined): AgentLabels | undefined => {
  if (!isRecordedSource(source)) {
    return undefined;
  }
  return { [AGENT_SOURCE_LABEL_KEY]: source };
};
