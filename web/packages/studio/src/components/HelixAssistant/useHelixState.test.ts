// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { HelixActivity } from '@studio/components/HelixAssistant/helixActivity';
import { ACTIVITY_HOLD_MS, useHelixState } from '@studio/components/HelixAssistant/useHelixState';
import { act, renderHook } from '@testing-library/react';

interface Props {
  activity: HelixActivity | null;
  isRunning: boolean;
  isAwaitingUserInput: boolean;
  isCelebrating: boolean;
}

const IDLE: Props = {
  activity: null,
  isRunning: false,
  isAwaitingUserInput: false,
  isCelebrating: false,
};

const renderState = (initialProps: Partial<Props> = {}) =>
  renderHook((props: Props) => useHelixState(props), {
    initialProps: { ...IDLE, ...initialProps },
  });

const advance = (ms: number) => {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
};

describe('useHelixState', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('is idle when nothing is happening', () => {
    expect(renderState().result.current).toBe('idle');
  });

  it('is thinking while a run has no matching tool activity', () => {
    expect(renderState({ isRunning: true }).result.current).toBe('thinking');
  });

  it.each(['building', 'docs'] as const)('shows %s while that tool runs', (activity) => {
    expect(renderState({ isRunning: true, activity }).result.current).toBe(activity);
  });

  it('holds a tool activity briefly after the call ends, then goes back to thinking', () => {
    const { result, rerender } = renderState({ isRunning: true, activity: 'building' });

    rerender({ ...IDLE, isRunning: true, activity: null });
    expect(result.current).toBe('building');

    advance(ACTIVITY_HOLD_MS - 1);
    expect(result.current).toBe('building');

    advance(1);
    expect(result.current).toBe('thinking');
  });

  it('switches straight to a new activity without waiting for the hold', () => {
    const { result, rerender } = renderState({ isRunning: true, activity: 'building' });

    rerender({ ...IDLE, isRunning: true, activity: 'docs' });
    expect(result.current).toBe('docs');
  });

  it('drops a held activity as soon as the run ends', () => {
    const { result, rerender } = renderState({ isRunning: true, activity: 'docs' });

    rerender({ ...IDLE, isRunning: false });
    expect(result.current).toBe('idle');

    // A later run starts as thinking, not with the old run's leftover activity.
    rerender({ ...IDLE, isRunning: true });
    expect(result.current).toBe('thinking');
  });

  it('shows input ahead of any tool activity while waiting on the user', () => {
    const { result } = renderState({
      isRunning: true,
      activity: 'building',
      isAwaitingUserInput: true,
    });

    expect(result.current).toBe('input');
  });

  it('shows done after a successful run', () => {
    expect(renderState({ isCelebrating: true }).result.current).toBe('done');
  });

  it('prefers a running state over a leftover celebration', () => {
    expect(renderState({ isRunning: true, isCelebrating: true }).result.current).toBe('thinking');
  });
});
