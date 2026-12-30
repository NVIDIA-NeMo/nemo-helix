// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_INTAKE_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_OPTIMIZATIONS_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_OPTIMIZATION_FORM_ENABLED', 'true');
});

import { getLegacyAgentDetailRedirect } from '@studio/routes/agents/AgentDetailRoute/legacyRedirect';

describe('getLegacyAgentDetailRedirect', () => {
  it.each([
    ['tab=logs', '/logs'],
    ['tab=chat-playground', '/chat'],
    ['tab=overview', ''],
    ['tab=nonsense', ''],
    ['tab=traces&view=spans&filters=abc', '/traces?view=spans&filters=abc'],
    ['tab=evaluations&view=experiments', '/evaluations?view=experiments'],
    ['tab=evaluations&action=run-evaluation', '/evaluations/new'],
    ['tab=optimizations', '/optimizations'],
    ['tab=optimizations&action=optimize', '/optimizations/new'],
    ['tab=optimizations&view=strategy', '/optimizations/new'],
    ['tab=optimizations&view=form', '/optimizations/new/config-tuning'],
    ['tab=optimizations&view=routing', '/optimizations/new/switchyard'],
  ])('maps ?%s to %s', (search, path) => {
    expect(getLegacyAgentDetailRedirect('ws', 'calc', new URLSearchParams(search))).toBe(
      `/workspaces/ws/agents/calc${path}`
    );
  });

  it('leaves other params alone', () => {
    expect(
      getLegacyAgentDetailRedirect('ws', 'calc', new URLSearchParams('page=2'))
    ).toBeUndefined();
  });
});
