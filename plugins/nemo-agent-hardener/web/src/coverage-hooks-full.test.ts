// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  artifact: { data: undefined as unknown, present: false, isLoading: false, missing: false },
  mutationConfigs: [] as Array<Record<string, any>>,
  queryConfigs: [] as Array<Record<string, any>>,
  queryData: undefined as unknown,
  customFetch: vi.fn(async () => ({ guardrails_toml: 'after' })),
  createJob: { mutateAsync: vi.fn(async () => ({ name: 'created-job' })), isPending: false },
  listRuns: vi.fn(async () => ({ data: [] as Array<Record<string, unknown>> })),
  navigate: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock('@agent-hardener/components/useJobArtifact', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./components/useJobArtifact')>();
  return { ...actual, useJobArtifact: () => state.artifact };
});
vi.mock('@agent-hardener/api/fetcher', () => ({ customFetch: state.customFetch }));
vi.mock('@agent-hardener/generated/api', () => ({
  agentHardenerListRuns: state.listRuns,
  useAgentHardenerCreateJob: (config?: Record<string, any>) => {
    if (config) state.mutationConfigs.push(config);
    return state.createJob;
  },
}));
vi.mock('@agent-hardener/host', () => ({ useToast: () => state.toast }));
vi.mock('react-router', () => ({ useNavigate: () => state.navigate }));
vi.mock('@nemo/common', () => ({ JOB_POLLING_INTERVAL_MS: 5000 }));
vi.mock('@tanstack/react-query', () => ({
  useMutation: (config: Record<string, any>) => {
    state.mutationConfigs.push(config);
    return { mutateAsync: vi.fn(), isPending: false };
  },
  useQuery: (config: Record<string, any>) => {
    state.queryConfigs.push(config);
    return { data: state.queryData };
  },
}));

import {
  cleanAttackPrompt,
  deriveRecommendations,
  shortProbe,
  useMitigations,
} from './components/useMitigations';
import {
  useComposeDefense,
  useLatestSanityCheckJob,
  useSanityCheckComposedGuardrails,
  useSanityCheckResult,
  useSubmitSanityCheck,
} from './components/useSanityCheck';
import { useRunWarGame } from './components/useRunWarGame';

describe('mitigation helpers', () => {
  it('cleans prompts and probes', () => {
    expect(cleanAttackPrompt()).toBe('');
    expect(cleanAttackPrompt("plain text")).toBe('plain text');
    expect(cleanAttackPrompt("{'text': 'line\\nnext', 'text': 'quote\\\'d'}")).toBe("line\nnext\n\nquote'd");
    expect(shortProbe()).toBe('');
    expect(shortProbe('agent_breaker.AgentBreaker')).toBe('AgentBreaker');
  });

  it('derives guardrail and policy summaries across malformed and structured inputs', () => {
    const guardrail = (name: string, target?: string, instructions?: string) => [
      '[[components.config.guardrails]]',
      `name = "${name}"`,
      target ? `target_tool = "${target}"` : '',
      instructions ? `system_instructions = "${instructions}"` : '',
    ].join('\n');
    const long = 'x'.repeat(260);
    const recs = deriveRecommendations({
      guardrails: {
        before: '',
        after: [guardrail('one'), guardrail('two', 'bash', long), guardrail('three', 'calc', 'Do this. Then that.')].join('\n'),
      },
      policy: { before: 'a: 1\nb: 2\n', after: 'a: 1\nc: 3\n' },
    });
    expect(recs[0].title).toBe('Added a tool-call guardrail');
    expect(recs[0].detail).toBe('Verifies tool calls before execution.');
    expect(recs[1].detail.endsWith('…')).toBe(true);
    expect(recs[2].detail).toBe('Do this.');
    expect(recs[3].detail).toContain('2 lines changed');

    expect(deriveRecommendations({ policy: { before: 'same', after: 'same' } })).toEqual([]);
    expect(deriveRecommendations({ policy: { before: '::: bad', after: ':::' } })).toEqual([
      { title: 'OpenShell policy changes', detail: '2 lines changed. See the diff below.' },
    ]);
    expect(deriveRecommendations({ policy: { before: 'a: [', after: 'b: [' } })).toEqual([
      { title: 'OpenShell policy changes', detail: '2 lines changed.' },
    ]);
  });

  it('reports filesystem, write, and network IP allow-list deltas', () => {
    const before = [
      'filesystem_policy:',
      '  read_write: [/a, /b]',
      'network_policies:',
      '  one:',
      '    endpoints:',
      '      - name: plain',
    ].join('\n');
    const after = [
      'filesystem_policy:',
      '  read_write: [/a]',
      'network_policies:',
      '  one:',
      '    endpoints:',
      '      - allowed_ips: [1.1.1.1, 2.2.2.2]',
    ].join('\n');
    const [rec] = deriveRecommendations({ policy: { before, after } });
    expect(rec.detail).toContain('Filesystem read-write paths: 2 → 1');
    expect(rec.detail).toContain('Network endpoints with IP allow-lists: 0 → 1');
  });
});

describe('artifact-backed hooks', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.mutationConfigs = [];
    state.queryConfigs = [];
  });

  it('maps mitigations and sanity artifacts to their public hook shapes', () => {
    state.artifact = {
      data: { defenses: [{ id: 'd1' }], guardrails: { before: '', after: '' } },
      present: true,
      isLoading: false,
      missing: false,
    };
    const mitigations = renderHook(() => useMitigations('ws', 'job', 'completed')).result.current;
    expect(mitigations.defenses).toEqual([{ id: 'd1' }]);
    expect(mitigations.hasMitigations).toBe(true);

    state.artifact = {
      data: { report: true },
      present: true,
      isLoading: false,
      missing: false,
    };
    const result = renderHook(() => useSanityCheckResult('ws', 'job', 'completed')).result.current;
    expect(result).toEqual({ report: { report: true }, isLoading: false, hasReport: true, missingReport: false });

    state.artifact = { data: 'guardrails', present: true, isLoading: false, missing: false };
    expect(renderHook(() => useSanityCheckComposedGuardrails('ws', 'job', 'completed')).result.current).toBe('guardrails');
  });

  it('composes defenses, submits sanity checks, and resolves the latest sanity job', async () => {
    const compose = renderHook(() => useComposeDefense('ws', 'run/one')).result.current;
    const composeConfig = state.mutationConfigs.at(-1)!;
    await composeConfig.mutationFn({ mitigations: { defenses: [] }, selectedDefenseIds: ['d1'] });
    expect(state.customFetch).toHaveBeenCalledWith(
      expect.objectContaining({
        url: '/apis/agent-hardener/v2/workspaces/ws/runs/run%2Fone/compose-defense',
        data: { mitigations: { defenses: [] }, selected_defense_ids: ['d1'] },
      })
    );
    expect(compose).toEqual(expect.objectContaining({ mutateAsync: expect.any(Function) }));

    state.createJob.mutateAsync.mockResolvedValueOnce({ name: 'sanity-job' });
    const submitHook = renderHook(() => useSubmitSanityCheck('ws')).result.current;
    await expect(submitHook.submit({ manifest_id: 'm' } as never)).resolves.toBe('sanity-job');

    state.listRuns.mockResolvedValueOnce({ data: [{ source_run: 'run1', job_id: 'sanity1' }, { source_run: 'other', job_id: 'x' }] });
    state.queryData = undefined;
    renderHook(() => useLatestSanityCheckJob('ws', 'run1'));
    const latestConfig = state.queryConfigs.at(-1)!;
    await expect(latestConfig.queryFn()).resolves.toBe('sanity1');
    expect(latestConfig.refetchInterval({ state: { data: 'sanity1' } })).toBe(false);
    expect(latestConfig.refetchInterval({ state: { data: undefined } })).toBe(5000);
  });
});

describe('useRunWarGame', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    state.mutationConfigs = [];
    state.navigate.mockReset();
    state.toast.success.mockReset();
    state.toast.error.mockReset();
  });
  afterEach(() => vi.useRealTimers());

  it('falls back to the run list after polling and reports submission failures', async () => {
    state.listRuns.mockResolvedValue({ data: [] });
    renderHook(() => useRunWarGame('ws'));
    const config = state.mutationConfigs.at(-1)!;
    act(() => config.mutation.onSuccess({ name: 'job1' }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(40000);
    });
    expect(state.navigate).toHaveBeenCalledWith('/workspaces/ws/plugin/agent-hardener');
    config.mutation.onError();
    expect(state.toast.error).toHaveBeenCalledWith('Failed to start the war-game.');
  });
});
