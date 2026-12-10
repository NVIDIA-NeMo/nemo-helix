// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { agentSpecSource } from '@studio/api/agents/useAgentSpecFileset';

const fileset = (storage: unknown): FilesetOutput =>
  ({ name: 'calc-ethos', workspace: 'ws', storage }) as FilesetOutput;

describe('agentSpecSource', () => {
  it('reads the repository, the tracked ref, and the pinned revision', () => {
    const source = agentSpecSource(
      fileset({
        type: 'github',
        owner: 'acme',
        repo: 'agents',
        revision: 'a'.repeat(40),
        original_revision: 'main',
        path: '',
      })
    );

    expect(source).toMatchObject({
      repository: 'acme/agents',
      trackedRevision: 'main',
      revision: 'a'.repeat(40),
    });
  });

  it('appends the sub-directory the fileset is scoped to', () => {
    const source = agentSpecSource(
      fileset({
        type: 'github',
        owner: 'acme',
        repo: 'agents',
        revision: 'abc',
        path: 'agents/calc',
      })
    );

    expect(source?.repository).toBe('acme/agents/agents/calc');
    expect(source?.webUrl).toBe('https://github.com/acme/agents/tree/abc/agents/calc');
  });

  it('reports no tracked ref for a fileset pinned to a commit', () => {
    const source = agentSpecSource(
      fileset({ type: 'github', owner: 'acme', repo: 'agents', revision: 'abc123' })
    );

    expect(source?.trackedRevision).toBeUndefined();
  });

  it('does not treat a commit recorded as its own original as a tracked ref', () => {
    const source = agentSpecSource(
      fileset({
        type: 'github',
        owner: 'acme',
        repo: 'agents',
        revision: 'abc123',
        original_revision: 'abc123',
      })
    );

    expect(source?.trackedRevision).toBeUndefined();
  });

  it('links commits on GitHub', () => {
    const source = agentSpecSource(
      fileset({ type: 'github', owner: 'acme', repo: 'agents', revision: 'abc' })
    );

    expect(source?.commitUrl?.('def')).toBe('https://github.com/acme/agents/commit/def');
  });

  it('reads a repository registered over SSH, which has no web view to link', () => {
    const source = agentSpecSource(
      fileset({
        type: 'git',
        url: 'git@gitlab.example.com:acme/agents.git',
        revision: 'a'.repeat(40),
        original_revision: 'main',
        path: 'agents/calc',
      })
    );

    expect(source).toEqual({
      repository: 'git@gitlab.example.com:acme/agents.git#agents/calc',
      trackedRevision: 'main',
      revision: 'a'.repeat(40),
    });
  });

  it('names the agent directory of a repository-rooted SSH fileset', () => {
    const source = agentSpecSource({
      ...fileset({
        type: 'git',
        url: 'git@gitlab.example.com:acme/agents.git',
        revision: 'abc123',
      }),
      custom_fields: { agent_spec_dir: 'agents/calc' },
    });

    expect(source?.repository).toBe('git@gitlab.example.com:acme/agents.git#agents/calc');
  });

  it('ignores a fileset that is not repository-backed', () => {
    expect(agentSpecSource(fileset({ type: 'local', path: '/data/calc' }))).toBeUndefined();
    expect(agentSpecSource(undefined)).toBeUndefined();
  });
});
