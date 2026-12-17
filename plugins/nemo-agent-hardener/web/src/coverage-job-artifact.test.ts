// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  results: undefined as Record<string, unknown> | undefined,
  resultOptions: null as Record<string, any> | null,
  artifactQuery: { data: undefined as unknown },
  queryConfigs: [] as Array<Record<string, any>>,
  download: vi.fn(async () => new Blob(['{"value":1}'])),
}));

vi.mock('@agent-hardener/generated/api', () => ({
  useAgentHardenerListJobResults: (
    _workspace: string,
    _job: string,
    _params: unknown,
    options: Record<string, any>
  ) => {
    state.resultOptions = options;
    return { data: state.results };
  },
  agentHardenerDownloadJobResult: state.download,
}));
vi.mock('@nemo/common', () => ({
  CJobTerminalStatuses: ['completed', 'failed', 'cancelled'],
  JOB_POLLING_INTERVAL_MS: 5000,
}));
vi.mock('@tanstack/react-query', () => ({
  useQuery: (config: Record<string, any>) => {
    state.queryConfigs.push(config);
    return state.artifactQuery;
  },
}));

import { parseJson, parseText, useJobArtifact } from './components/useJobArtifact';

describe('useJobArtifact', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    state.results = undefined;
    state.artifactQuery = { data: undefined };
    state.queryConfigs = [];
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('disables work without a job and exposes a present artifact after download', async () => {
    const { rerender } = renderHook(() =>
      useJobArtifact('ws', undefined, 'validation', parseJson, 'completed')
    );
    expect(state.resultOptions?.query.enabled).toBe(false);
    expect(state.queryConfigs.at(-1)?.enabled).toBe(false);
    expect(rerender).toBeTypeOf('function');

    state.results = { data: [{ name: 'validation' }, { name: 'other' }] };
    state.artifactQuery = { data: { value: 7 } };
    const rendered = renderHook(() =>
      useJobArtifact('ws', 'job', 'validation', parseJson, 'completed')
    );
    expect(rendered.result.current).toEqual({
      data: { value: 7 },
      present: true,
      isLoading: false,
      missing: false,
    });
    const artifactConfig = state.queryConfigs.at(-1)!;
    expect(artifactConfig.enabled).toBe(true);
    await artifactConfig.queryFn();
    expect(state.download).toHaveBeenCalledWith('ws', 'job', 'validation');
    expect(state.resultOptions?.query.refetchInterval({ state: { data: state.results } })).toBe(false);
  });

  it('keeps loading while active and reports a missing terminal artifact after the grace period', () => {
    state.results = { data: [] };
    const { result, rerender } = renderHook(
      ({ status }) => useJobArtifact('ws', 'job', 'validation', parseJson, status),
      { initialProps: { status: 'running' as never } }
    );
    expect(result.current.isLoading).toBe(true);
    expect(result.current.missing).toBe(false);
    expect(state.resultOptions?.query.refetchInterval({ state: { data: { data: [] } } })).toBe(5000);

    rerender({ status: 'completed' as never });
    expect(result.current.isLoading).toBe(true);
    act(() => vi.advanceTimersByTime(20000));
    expect(result.current.missing).toBe(true);
    expect(result.current.isLoading).toBe(false);
    expect(state.resultOptions?.query.refetchInterval({ state: { data: { data: [] } } })).toBe(false);
  });

  it('parses JSON and text blobs', async () => {
    await expect(parseJson<{ value: number }>(new Blob(['{"value":2}']))).resolves.toEqual({ value: 2 });
    await expect(parseText(new Blob(['plain text']))).resolves.toBe('plain text');
  });
});
