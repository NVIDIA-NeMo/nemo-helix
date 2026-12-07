// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_OPTIMIZER_ENABLED', 'true');
  vi.stubEnv('VITE_FF_INTAKE_ENABLED', 'true');
});

import {
  getAgentDetailRoute,
  getAgentsListRoute,
  getIntakeTracesRoute,
  getOptimizerRoute,
} from '@studio/routes/utils';

const ws = 'test-workspace';

describe('Traces and Insights link helpers', () => {
  it('links Traces to the agent Traces tab, or the agents list without an agent', () => {
    expect(getIntakeTracesRoute(ws, { agentName: 'a' })).toBe(
      `${getAgentDetailRoute(ws, 'a')}?tab=traces`
    );
    expect(getIntakeTracesRoute(ws)).toBe(getAgentsListRoute(ws));
  });

  it('links Insights to the agent Insights tab, or the agents list without an agent', () => {
    expect(getOptimizerRoute(ws, { agentName: 'a' })).toBe(
      `${getAgentDetailRoute(ws, 'a')}?tab=insights`
    );
    expect(getOptimizerRoute(ws)).toBe(getAgentsListRoute(ws));
  });
});
