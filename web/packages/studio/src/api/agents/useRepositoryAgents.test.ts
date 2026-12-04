// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { agentsInRepository } from '@studio/api/agents/useRepositoryAgents';

const FABRIC_YAML = 'config_format: nemo-agents-spec-v1\nname: calc\n';

describe('agentsInRepository', () => {
  it('lists each directory whose agent config resolves, with the file that holds it', async () => {
    const result = await agentsInRepository({
      paths: ['agent.yaml', 'agents/support/support.yaml', 'agents/support/prompts.yaml'],
      contents: {
        'agent.yaml': FABRIC_YAML,
        'agents/support/support.yaml': FABRIC_YAML,
        'agents/support/prompts.yaml': 'greeting: hi\n',
      },
    });

    expect(result.directories.map(({ path, configFile }) => ({ path, configFile }))).toEqual([
      { path: '', configFile: 'agent.yaml' },
      { path: 'agents/support', configFile: 'support.yaml' },
    ]);
    expect(result.directories[0]?.config).toMatchObject({ name: 'calc' });
    expect(result.problems).toEqual([]);
    expect(result.unchecked).toEqual([]);
  });

  it('ignores a lone YAML file that is not an agent config', async () => {
    const result = await agentsInRepository({
      paths: ['mkdocs.yml'],
      contents: { 'mkdocs.yml': 'site_name: docs\n' },
    });

    expect(result).toEqual({ directories: [], problems: [], unchecked: [] });
  });

  it('reports a broken agent.yaml and a directory holding more than one config', async () => {
    const result = await agentsInRepository({
      paths: ['a.yaml', 'b.yaml', 'agents/calc/agent.yaml'],
      contents: {
        'a.yaml': FABRIC_YAML,
        'b.yaml': FABRIC_YAML,
        'agents/calc/agent.yaml': 'config_format: nat-workflow-v1\n',
      },
    });

    expect(result.directories).toEqual([]);
    expect(result.problems).toEqual([
      'The repository root holds more than one agent config (a.yaml, b.yaml).',
      expect.stringMatching(/^agents\/calc\/agent\.yaml must set config_format/),
    ]);
  });

  it('leaves a directory unchecked when the lookup did not return all of its candidates', async () => {
    const result = await agentsInRepository({
      paths: ['agents/a/one.yaml', 'agents/a/two.yaml', 'agents/b/agent.yaml'],
      contents: { 'agents/a/one.yaml': FABRIC_YAML, 'agents/b/agent.yaml': FABRIC_YAML },
    });

    expect(result.directories.map(({ path }) => path)).toEqual(['agents/b']);
    expect(result.unchecked).toEqual(['agents/a']);
  });
});
