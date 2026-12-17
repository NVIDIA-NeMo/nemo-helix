// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { act, renderHook, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  mutationConfigs: [] as Array<Record<string, unknown>>,
  queryConfigs: [] as Array<Record<string, unknown>>,
  navigate: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
  eventCalls: 0,
}));

vi.mock('@tanstack/react-query', () => ({
  useMutation: vi.fn((config: Record<string, unknown>) => {
    state.mutationConfigs.push(config);
    return { mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false };
  }),
  useQuery: vi.fn((config: Record<string, unknown>) => {
    state.queryConfigs.push(config);
    const key = config.queryKey as unknown[] | undefined;
    if (key?.[0] === 'agent-hardener-job-artifact') return { data: { parsed: true } };
    return { data: undefined };
  }),
}));

vi.mock('@agent-hardener/generated/api', () => ({
  useAgentHardenerListJobResults: vi.fn(() => ({ data: { data: [{ name: 'result' }] } })),
  agentHardenerDownloadJobResult: vi.fn(async () => new Blob(['{}'])),
  useAgentHardenerCreateJob: vi.fn((config: Record<string, unknown>) => {
    state.mutationConfigs.push(config);
    return { mutate: vi.fn(), mutateAsync: vi.fn() };
  }),
  agentHardenerListRuns: vi.fn(async () => ({ data: [{ name: 'run1', job_id: 'job1' }] })),
  useAgentHardenerGetEvents: vi.fn(() => {
    state.eventCalls += 1;
    return state.eventCalls === 1
      ? { data: { events: [{ id: 1, event: 'phase_started', payload: { phase: 'recon' } }, { id: 'bad' }] } }
      : { data: { events: [] } };
  }),
}));

vi.mock('@agent-hardener/host', () => ({ useToast: () => state.toast }));
vi.mock('react-router', () => ({ useNavigate: () => state.navigate }));

import { useJobArtifact } from './components/useJobArtifact';
import { useRunWarGame } from './components/useRunWarGame';

describe('agent-hardener hooks', () => {
  it('returns a present job artifact', () => {
    const { result } = renderHook(() =>
      useJobArtifact('ws', 'job', 'result', async () => 'parsed', 'completed'),
    );
    expect(result.current.present).toBe(true);
    expect(result.current.data).toEqual({ parsed: true });
    expect(result.current.isLoading).toBe(false);
  });

  it('navigates to a run created by the war-game job', async () => {
    const { result } = renderHook(() => useRunWarGame('ws'));
    expect(result.current).toBeTruthy();
    const config = state.mutationConfigs.find((entry) => 'mutation' in entry)?.mutation as Record<string, unknown> | undefined;
    await act(async () => {
      (config?.onSuccess as (job: { name: string }) => void)({ name: 'job1' });
    });
    await waitFor(() => expect(state.navigate).toHaveBeenCalledWith('/workspaces/ws/plugin/agent-hardener/run1'));
  });
});
