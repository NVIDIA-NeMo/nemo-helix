// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isPlainObject } from '@nemo/common/src/utils/isPlainObject';
import type { AgentConfig } from '@nemo/sdk/generated/agents/schema/AgentConfig';
import type { AgentEnvironmentInline } from '@nemo/sdk/generated/agents/schema/AgentEnvironmentInline';
import type { EnvironmentSpecInline } from '@nemo/sdk/generated/agents/schema/EnvironmentSpecInline';

export const NO_ENVIRONMENT = '__none__';

const BRACED_VAR = /\$\{([^}]+)\}/g;

const PLATFORM_ENV = ['NHX_WORKSPACE', 'NHX_AGENT_NAME', 'NHX_BASE_URL'];

const recordValues = (value: unknown): unknown[] =>
  isPlainObject(value) ? Object.values(value) : [];

const recordKeys = (value: unknown): string[] => (isPlainObject(value) ? Object.keys(value) : []);

/** The environment's name, qualified only when it lives outside `workspace`. */
export const environmentLabel = (
  environment: string | AgentEnvironmentInline | undefined,
  workspace: string
): string | undefined => {
  if (environment === undefined) {
    return undefined;
  }
  if (typeof environment !== 'string') {
    return 'Inline';
  }
  const prefix = `${workspace}/`;
  return environment.startsWith(prefix) ? environment.slice(prefix.length) : environment;
};

const mcpEnvReferences = (config: AgentConfig | undefined): string[] => {
  const mcp = config?.['mcp'];
  const servers = isPlainObject(mcp) ? recordValues(mcp['servers']) : [];
  const values = servers.flatMap((server) =>
    isPlainObject(server) ? recordValues(server['env']) : []
  );
  const names = values.flatMap((value) =>
    typeof value === 'string' ? Array.from(value.matchAll(BRACED_VAR), ([, name = '']) => name) : []
  );
  return [...new Set(names)];
};

const boundNames = (config: AgentConfig | undefined, spec: EnvironmentSpecInline | undefined) => {
  const environment = config?.['environment'];
  return new Set([
    ...PLATFORM_ENV,
    ...recordKeys(isPlainObject(environment) ? environment['env'] : undefined),
    ...recordKeys(spec?.env),
    ...recordKeys(spec?.secrets),
    ...Object.values(spec?.mcp ?? {}).flatMap((fulfillment) => recordKeys(fulfillment.secrets)),
  ]);
};

/** `${VAR}` references in MCP server env that neither the agent nor the environment spec binds. */
export const unboundMcpEnvReferences = (
  config: AgentConfig | undefined,
  spec: EnvironmentSpecInline | undefined
): string[] => {
  const bound = boundNames(config, spec);
  return mcpEnvReferences(config).filter((name) => !bound.has(name));
};
