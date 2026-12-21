// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { sinceFor } from '@studio/routes/agents/AgentDetailRoute/analysis/analysisSince';

const now = new Date('2026-10-09T12:00:00Z');

describe('sinceFor', () => {
  it('reads a periodic cursor without a zone as UTC', () => {
    expect(sinceFor('periodic-cursor', { now, periodicCursor: '2026-10-09T02:10:13.237316' })).toBe(
      '2026-10-09T02:10:13.237Z'
    );
  });

  it('counts the day, week, two-week and month presets back from now', () => {
    expect(sinceFor('day', { now })).toBe('2026-10-08T12:00:00.000Z');
    expect(sinceFor('week', { now })).toBe('2026-10-02T12:00:00.000Z');
    expect(sinceFor('two-weeks', { now })).toBe('2026-09-25T12:00:00.000Z');
    expect(sinceFor('month', { now })).toBe('2026-09-09T12:00:00.000Z');
  });

  it('clamps Last month to the end of a shorter month', () => {
    const endOfMarch = new Date(2026, 2, 31, 12);
    expect(sinceFor('month', { now: endOfMarch })).toBe(new Date(2026, 1, 28, 12).toISOString());
  });

  it('has no bound for all history, a missing cursor, or an unusable custom date', () => {
    expect(sinceFor('all', { now })).toBeUndefined();
    expect(sinceFor('periodic-cursor', { now })).toBeUndefined();
    expect(sinceFor('custom', { now })).toBeUndefined();
    expect(sinceFor('custom', { now, custom: new Date('not a date') })).toBeUndefined();
  });

  it('rejects a custom date after today', () => {
    expect(sinceFor('custom', { now, custom: new Date(2026, 9, 12) })).toBeUndefined();
  });

  it('starts a custom date at local midnight', () => {
    expect(sinceFor('custom', { now, custom: new Date(2026, 9, 1, 15, 30) })).toBe(
      new Date(2026, 9, 1).toISOString()
    );
  });

  it('accepts today as a custom date', () => {
    expect(sinceFor('custom', { now, custom: now })).toBe(
      new Date(now.getFullYear(), now.getMonth(), now.getDate()).toISOString()
    );
  });
});
