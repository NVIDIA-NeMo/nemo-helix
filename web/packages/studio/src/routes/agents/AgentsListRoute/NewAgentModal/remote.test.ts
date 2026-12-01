// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  buildRemoteAgentConfig,
  isRemoteBaseUrl,
  remoteBaseUrlProblem,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/remote';

describe('buildRemoteAgentConfig', () => {
  it('builds a remote-agent Fabric config with no credential and telemetry off', () => {
    expect(
      buildRemoteAgentConfig({
        name: 'support-agent',
        baseUrl: ' https://agent.example.com/v1 ',
        apiType: 'anthropic-messages',
        model: 'support-v2',
      })
    ).toEqual({
      config_format: 'nemo-agents-spec-v1',
      name: 'support-agent',
      default_harness: 'remote-agent',
      harnesses: {
        'remote-agent': {
          kind: 'remote-agent',
          settings: { base_url: 'https://agent.example.com/v1', api_type: 'anthropic-messages' },
        },
      },
      models: { default: { provider: 'remote', model: 'support-v2' } },
      telemetry: { enabled: false },
    });
  });

  it('names the model after the agent when none is given', () => {
    const config = buildRemoteAgentConfig({
      name: 'support-agent',
      baseUrl: 'http://localhost:9000/v1',
      apiType: 'openai-responses',
      model: '  ',
    });

    expect(config.models).toEqual({ default: { provider: 'remote', model: 'support-agent' } });
  });
});

describe('remote base URL validation', () => {
  it.each(['https://agent.example.com/v1', 'http://localhost:9000/v1'])('accepts %s', (url) => {
    expect(isRemoteBaseUrl(url)).toBe(true);
    expect(remoteBaseUrlProblem(url)).toBeUndefined();
  });

  it.each(['agent.example.com/v1', 'ftp://agent.example.com', 'https:/agent'])(
    'rejects %s',
    (url) => {
      expect(isRemoteBaseUrl(url)).toBe(false);
      expect(remoteBaseUrlProblem(url)).toMatch(/http:\/\/ or https:\/\//);
    }
  );

  it('reports no problem for an empty field', () => {
    expect(isRemoteBaseUrl('')).toBe(false);
    expect(remoteBaseUrlProblem('')).toBeUndefined();
  });
});
