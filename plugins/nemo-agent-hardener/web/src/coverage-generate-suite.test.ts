// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { act, renderHook, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  createMutate: vi.fn(),
  patchMutate: vi.fn(),
  toast: { error: vi.fn() },
  createConfig: null as Record<string, unknown> | null,
  job: {
    status: 'running',
    attempt_id: 'attempt',
    status_details: {
      interview: { round: 1, questions: [] },
      review: { round: 2, suite: [] },
    },
  } as Record<string, unknown> | undefined,
  listRuns: vi.fn(async () => ({ data: [{ name: 'run1', job_id: 'job1' }] })),
}));

vi.mock('@agent-hardener/host', () => ({ useToast: () => state.toast }));
vi.mock('@agent-hardener/components/swarm/useSwarmEvents', () => ({ useSwarmEvents: () => [] }));
vi.mock('@nemo/common', () => ({
  CJobTerminalStatuses: ['completed', 'failed'],
  getJobRefetchInterval: () => false,
}));
vi.mock('@agent-hardener/api/platform', () => ({
  useHelixSdk: () => ({
    useJobsGetJob: (_workspace: string, _job: string, options: { query: { refetchInterval: (query: { state: { data?: Record<string, unknown> } }) => unknown } }) => {
      options.query.refetchInterval({ state: { data: state.job } });
      return { data: state.job };
    },
    useJobsUpdateJobAttemptStatusDetails: () => ({ mutate: state.patchMutate, isPending: false }),
  }),
}));
vi.mock('@agent-hardener/generated/api', () => ({
  agentHardenerListRuns: state.listRuns,
  useAgentHardenerCreateSynthBenignJob: vi.fn((config: Record<string, unknown>) => {
    state.createConfig = config;
    return { mutate: state.createMutate, isPending: false };
  }),
}));

import { useGenerateBenignSuite } from './components/useGenerateBenignSuite';

describe('useGenerateBenignSuite', () => {
  it('adopts a running generation and exposes HITL actions', async () => {
    const { result } = renderHook(() => useGenerateBenignSuite('ws', 'manifest'));
    await waitFor(() => expect(result.current.active).toBe(true));
    expect(result.current.interview?.round).toBe(1);
    expect(result.current.review?.round).toBe(2);

    act(() => result.current.start());
    expect(state.createMutate).toHaveBeenCalled();

    act(() => result.current.submitInterview([{ gap: 'g', question: 'q', answer: 'a' }]));
    expect(state.patchMutate).toHaveBeenCalled();
    act(() => result.current.submitReview([{ tool: 't', payload: 'p' }]));
    expect(state.patchMutate).toHaveBeenCalledTimes(2);

    const mutation = (state.createConfig as { mutation: { onSuccess: (job: { name: string }) => void } }).mutation;
    act(() => mutation.onSuccess({ name: 'job2' }));
    expect(state.createMutate).not.toHaveBeenCalledTimes(2);
  });

  it('resolves a newly created run, reports failures, and completes terminal jobs once', async () => {
    state.listRuns.mockResolvedValue({ data: [{ name: 'run2', job_id: 'job2' }] });
    state.job = { status: 'completed', attempt_id: 'attempt', status_details: {} };
    const onComplete = vi.fn();
    const { result, rerender } = renderHook(() =>
      useGenerateBenignSuite('ws', 'manifest', onComplete)
    );
    const mutation = (state.createConfig as { mutation: Record<string, (job: { name: string }) => void> }).mutation;
    act(() => mutation.onSuccess({ name: 'job2' }));
    await waitFor(() => expect(state.listRuns).toHaveBeenCalled());
    await waitFor(() => expect(onComplete).toHaveBeenCalledTimes(1));
    expect(result.current.starting).toBe(false);
    rerender();
    expect(onComplete).toHaveBeenCalledTimes(1);
    act(() => mutation.onError({ name: 'failed-job' }));
    expect(state.toast.error).toHaveBeenCalledWith('Failed to start benign-suite generation.');
  });
});
