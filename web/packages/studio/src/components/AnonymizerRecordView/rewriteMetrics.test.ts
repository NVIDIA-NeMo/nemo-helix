// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  compareRewriteMetric,
  formatFlag,
  formatScore,
  isRewriteMetricKey,
  matchesRewriteMetricFilters,
  readRewriteMetrics,
  summarizeRewriteMetrics,
  type RewriteMetrics,
} from '@studio/components/AnonymizerRecordView/rewriteMetrics';

const metrics = (overrides: Partial<RewriteMetrics> = {}): RewriteMetrics => ({
  utilityScore: null,
  leakageMass: null,
  weightedLeakageRate: null,
  anyHighLeaked: null,
  needsHumanReview: null,
  ...overrides,
});

describe('readRewriteMetrics', () => {
  it('reads the user-facing rewrite columns', () => {
    expect(
      readRewriteMetrics({
        utility_score: 0.82,
        leakage_mass: 1.5,
        weighted_leakage_rate: 0.1,
        any_high_leaked: false,
        needs_human_review: true,
      })
    ).toEqual({
      utilityScore: 0.82,
      leakageMass: 1.5,
      weightedLeakageRate: 0.1,
      anyHighLeaked: false,
      needsHumanReview: true,
    });
  });

  it('treats missing, null and mistyped values as unavailable', () => {
    expect(readRewriteMetrics({})).toEqual(metrics());
    expect(
      readRewriteMetrics({
        utility_score: null,
        leakage_mass: Number.NaN,
        weighted_leakage_rate: '0.2',
        any_high_leaked: 0,
        needs_human_review: 'false',
      })
    ).toEqual(metrics());
  });

  it('keeps a zero score and a false flag', () => {
    expect(readRewriteMetrics({ leakage_mass: 0, any_high_leaked: false })).toEqual(
      metrics({ leakageMass: 0, anyHighLeaked: false })
    );
  });
});

describe('formatScore and formatFlag', () => {
  it('render unavailable values as Unavailable, never as 0 or No', () => {
    expect(formatScore(null)).toBe('Unavailable');
    expect(formatFlag(null)).toBe('Unavailable');
  });

  it('format known values', () => {
    expect(formatScore(0)).toBe('0.00');
    expect(formatScore(0.876)).toBe('0.88');
    expect(formatFlag(true)).toBe('Yes');
    expect(formatFlag(false)).toBe('No');
  });
});

describe('compareRewriteMetric', () => {
  const rows = [
    metrics({ utilityScore: 0.5 }),
    metrics(),
    metrics({ utilityScore: 0.9 }),
    metrics({ utilityScore: 0.1 }),
  ];
  const sorted = (desc: boolean) =>
    [...rows]
      .sort((a, b) => compareRewriteMetric(a, b, 'utilityScore', desc))
      .map((row) => row.utilityScore);

  it('sorts unavailable values last in both directions', () => {
    expect(sorted(false)).toEqual([0.1, 0.5, 0.9, null]);
    expect(sorted(true)).toEqual([0.9, 0.5, 0.1, null]);
  });

  it('orders flags with true above false when descending', () => {
    const flags = [metrics({ needsHumanReview: false }), metrics({ needsHumanReview: true })];
    expect(
      flags
        .sort((a, b) => compareRewriteMetric(a, b, 'needsHumanReview', true))
        .map((row) => row.needsHumanReview)
    ).toEqual([true, false]);
  });
});

describe('isRewriteMetricKey', () => {
  it('accepts metric keys only', () => {
    expect(isRewriteMetricKey('utilityScore')).toBe(true);
    expect(isRewriteMetricKey('count')).toBe(false);
    expect(isRewriteMetricKey('toString')).toBe(false);
  });
});

describe('matchesRewriteMetricFilters', () => {
  it('keeps every row with no filter on', () => {
    expect(
      matchesRewriteMetricFilters(metrics(), { needsHumanReview: false, anyHighLeaked: false })
    ).toBe(true);
  });

  it('keeps only rows flagged true, not unavailable ones', () => {
    const filters = { needsHumanReview: true, anyHighLeaked: false };
    expect(matchesRewriteMetricFilters(metrics({ needsHumanReview: true }), filters)).toBe(true);
    expect(matchesRewriteMetricFilters(metrics({ needsHumanReview: false }), filters)).toBe(false);
    expect(matchesRewriteMetricFilters(metrics(), filters)).toBe(false);
  });

  it('combines filters', () => {
    const filters = { needsHumanReview: true, anyHighLeaked: true };
    expect(
      matchesRewriteMetricFilters(
        metrics({ needsHumanReview: true, anyHighLeaked: false }),
        filters
      )
    ).toBe(false);
    expect(
      matchesRewriteMetricFilters(metrics({ needsHumanReview: true, anyHighLeaked: true }), filters)
    ).toBe(true);
  });
});

describe('summarizeRewriteMetrics', () => {
  it('summarizes counts, averages and the median over available values', () => {
    expect(
      summarizeRewriteMetrics([
        metrics({ utilityScore: 0.2, leakageMass: 1, needsHumanReview: true, anyHighLeaked: true }),
        metrics({
          utilityScore: 0.6,
          leakageMass: 3,
          needsHumanReview: false,
          anyHighLeaked: false,
        }),
        metrics({ utilityScore: 1, needsHumanReview: true }),
        metrics(),
      ])
    ).toEqual({
      records: 4,
      needsHumanReview: 2,
      anyHighLeaked: 1,
      meanUtility: 0.6,
      medianUtility: 0.6,
      meanLeakageMass: 2,
    });
  });

  it('averages the middle pair for an even count', () => {
    expect(
      summarizeRewriteMetrics([metrics({ utilityScore: 0.2 }), metrics({ utilityScore: 0.4 })])
        .medianUtility
    ).toBeCloseTo(0.3);
  });

  it('reports unavailable, not zero, when no record has a metric', () => {
    expect(summarizeRewriteMetrics([metrics(), metrics()])).toEqual({
      records: 2,
      needsHumanReview: null,
      anyHighLeaked: null,
      meanUtility: null,
      medianUtility: null,
      meanLeakageMass: null,
    });
  });

  it('handles no records', () => {
    expect(summarizeRewriteMetrics([]).records).toBe(0);
  });
});
