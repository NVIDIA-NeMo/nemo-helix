// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { environmentLabel, unboundMcpEnvReferences } from '@studio/api/agents/agentEnvironment';

const config = {
  environment: { env: { LOG_LEVEL: 'debug' } },
  mcp: {
    servers: {
      github: { command: 'gh-mcp', env: { GITHUB_TOKEN: '${TEAMS_TOP_GITHUB_TOKEN}' } },
      slack: {
        env: {
          HOOK: '${SLACK_HOOK}',
          LEVEL: '${LOG_LEVEL}',
          API: '${NHX_BASE_URL}',
          PLAIN: 'literal',
        },
      },
      remote: { url: 'https://example.com/mcp' },
    },
  },
};

describe('unboundMcpEnvReferences', () => {
  it('lists every referenced var that neither the agent nor the platform sets when there is no spec', () => {
    expect(unboundMcpEnvReferences(config, undefined)).toEqual([
      'TEAMS_TOP_GITHUB_TOKEN',
      'SLACK_HOOK',
    ]);
  });

  it('drops vars the spec binds through env, secrets or an MCP fulfillment', () => {
    expect(
      unboundMcpEnvReferences(config, {
        secrets: { TEAMS_TOP_GITHUB_TOKEN: 'default/gh' },
        mcp: { slack: { url: 'https://slack', secrets: { SLACK_HOOK: 'default/hook' } } },
      })
    ).toEqual([]);
    expect(unboundMcpEnvReferences(config, { env: { SLACK_HOOK: 'x' } })).toEqual([
      'TEAMS_TOP_GITHUB_TOKEN',
    ]);
  });

  it('ignores configs without MCP servers', () => {
    expect(unboundMcpEnvReferences({}, undefined)).toEqual([]);
    expect(unboundMcpEnvReferences({ mcp: { servers: 'bad' } }, undefined)).toEqual([]);
  });
});

describe('environmentLabel', () => {
  it('drops the prefix only for an environment in the same workspace', () => {
    expect(environmentLabel('default/teams-top', 'default')).toBe('teams-top');
    expect(environmentLabel('shared/teams-top', 'default')).toBe('shared/teams-top');
    expect(environmentLabel('teams-top', 'default')).toBe('teams-top');
  });

  it('labels an inline environment and leaves a missing one undefined', () => {
    expect(environmentLabel({ environment_spec: 'spec' }, 'default')).toBe('Inline');
    expect(environmentLabel(undefined, 'default')).toBeUndefined();
  });
});
