// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  computeCompletionMetrics,
  getAgentReasoningDelta,
  getProgressDelta,
  getReasoningDelta,
  getUsageCompletionTokens,
} from '@nemo/common/src/components/AssistantChat/completionMetrics';

describe('getReasoningDelta', () => {
  it('reads reasoning_content', () => {
    expect(getReasoningDelta({ choices: [{ delta: { reasoning_content: 'hmm' } }] })).toBe('hmm');
  });

  it('reads reasoning', () => {
    expect(getReasoningDelta({ choices: [{ delta: { reasoning: 'hmm' } }] })).toBe('hmm');
  });

  it('returns empty string for content-only and usage-only chunks', () => {
    expect(getReasoningDelta({ choices: [{ delta: { content: 'hi' } }] })).toBe('');
    expect(getReasoningDelta({ choices: [] })).toBe('');
    expect(getReasoningDelta(null)).toBe('');
  });
});

describe('getProgressDelta', () => {
  it('reads the nemo_progress extension', () => {
    const progress = { id: 't1', name: 'search', status: 'running', arguments: '{}' };
    expect(getProgressDelta({ choices: [{ delta: { nemo_progress: progress } }] })).toEqual(
      progress
    );
  });

  it.each([
    { delta: { content: 'hi' } },
    { delta: { nemo_progress: { id: 't1', name: 'search', status: 'paused' } } },
    { delta: { nemo_progress: { name: 'search', status: 'running' } } },
  ])('ignores deltas without valid progress: %j', (choice) => {
    expect(getProgressDelta({ choices: [choice] })).toBeUndefined();
  });
});

describe('getAgentReasoningDelta', () => {
  it('reads the nemo_reasoning extension and ignores incomplete payloads', () => {
    const reasoning = { agent: 'researcher', agent_id: 'sub', text: 'Need x.' };
    expect(getAgentReasoningDelta({ choices: [{ delta: { nemo_reasoning: reasoning } }] })).toEqual(
      reasoning
    );
    expect(
      getAgentReasoningDelta({ choices: [{ delta: { nemo_reasoning: { agent: 'researcher' } } }] })
    ).toBeUndefined();
  });
});

describe('getUsageCompletionTokens', () => {
  it('reads usage.completion_tokens', () => {
    expect(getUsageCompletionTokens({ usage: { completion_tokens: 42 } })).toBe(42);
  });

  it('ignores missing, null, and zero usage', () => {
    expect(getUsageCompletionTokens({})).toBeUndefined();
    expect(getUsageCompletionTokens({ usage: null })).toBeUndefined();
    expect(getUsageCompletionTokens({ usage: { completion_tokens: 0 } })).toBeUndefined();
  });
});

describe('computeCompletionMetrics', () => {
  it('prefers usage tokens over the character estimate', () => {
    const metrics = computeCompletionMetrics({
      totalMs: 10_000,
      firstTokenMs: 1_000,
      usageTokens: 900,
      outputChars: 40,
      chunkCount: 10,
    });
    expect(metrics.completionTokens).toBe(900);
  });

  it('measures throughput from first token to end', () => {
    const metrics = computeCompletionMetrics({
      totalMs: 10_000,
      firstTokenMs: 1_000,
      usageTokens: 900,
      outputChars: 0,
      chunkCount: 0,
    });
    expect(metrics.tokensPerSec).toBeCloseTo(100);
  });

  it('estimates tokens from characters when usage is missing', () => {
    const metrics = computeCompletionMetrics({
      totalMs: 2_000,
      firstTokenMs: 0,
      outputChars: 400,
      chunkCount: 5,
    });
    expect(metrics.completionTokens).toBe(100);
    expect(metrics.tokensPerSec).toBeCloseTo(50);
  });

  it('falls back to total time when the generation window is tiny', () => {
    const metrics = computeCompletionMetrics({
      totalMs: 2_000,
      firstTokenMs: 1_990,
      usageTokens: 200,
      outputChars: 0,
      chunkCount: 1,
    });
    expect(metrics.tokensPerSec).toBeCloseTo(100);
  });
});
