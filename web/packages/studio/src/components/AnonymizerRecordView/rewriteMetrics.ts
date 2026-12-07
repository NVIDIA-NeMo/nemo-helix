// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/** Mirrors the user-facing rewrite columns in `anonymizer.engine.constants`. */
export const REWRITE_METRIC_COLUMNS = {
  utilityScore: 'utility_score',
  leakageMass: 'leakage_mass',
  weightedLeakageRate: 'weighted_leakage_rate',
  anyHighLeaked: 'any_high_leaked',
  needsHumanReview: 'needs_human_review',
} as const;

export const UNAVAILABLE = 'Unavailable';

export interface RewriteMetrics {
  readonly utilityScore: number | null;
  readonly leakageMass: number | null;
  readonly weightedLeakageRate: number | null;
  readonly anyHighLeaked: boolean | null;
  readonly needsHumanReview: boolean | null;
}

export type RewriteMetricKey = keyof RewriteMetrics;

export const REWRITE_METRIC_LABELS: Record<RewriteMetricKey, string> = {
  utilityScore: 'Utility',
  leakageMass: 'Leakage mass',
  weightedLeakageRate: 'Weighted leakage rate',
  anyHighLeaked: 'High leak',
  needsHumanReview: 'Needs review',
};

const asScore = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

const asFlag = (value: unknown): boolean | null => (typeof value === 'boolean' ? value : null);

export const readRewriteMetrics = (row: Record<string, unknown>): RewriteMetrics => ({
  utilityScore: asScore(row[REWRITE_METRIC_COLUMNS.utilityScore]),
  leakageMass: asScore(row[REWRITE_METRIC_COLUMNS.leakageMass]),
  weightedLeakageRate: asScore(row[REWRITE_METRIC_COLUMNS.weightedLeakageRate]),
  anyHighLeaked: asFlag(row[REWRITE_METRIC_COLUMNS.anyHighLeaked]),
  needsHumanReview: asFlag(row[REWRITE_METRIC_COLUMNS.needsHumanReview]),
});

export const formatScore = (value: number | null): string => {
  if (value === null) {
    return UNAVAILABLE;
  }
  return value.toFixed(2);
};

export const formatFlag = (value: boolean | null): string => {
  if (value === null) {
    return UNAVAILABLE;
  }
  return value ? 'Yes' : 'No';
};

/** Sorts unavailable values last in either direction. */
export const compareRewriteMetric = (
  a: RewriteMetrics,
  b: RewriteMetrics,
  key: RewriteMetricKey,
  desc: boolean
): number => {
  const left = a[key];
  const right = b[key];
  if (left === null && right === null) {
    return 0;
  }
  if (left === null) {
    return 1;
  }
  if (right === null) {
    return -1;
  }
  const order = Number(left) - Number(right);
  return desc ? -order : order;
};

export const isRewriteMetricKey = (id: string): id is RewriteMetricKey =>
  Object.hasOwn(REWRITE_METRIC_LABELS, id);

export interface RewriteMetricFilters {
  readonly needsHumanReview: boolean;
  readonly anyHighLeaked: boolean;
}

export const matchesRewriteMetricFilters = (
  metrics: RewriteMetrics,
  filters: RewriteMetricFilters
): boolean => {
  if (filters.needsHumanReview && metrics.needsHumanReview !== true) {
    return false;
  }
  if (filters.anyHighLeaked && metrics.anyHighLeaked !== true) {
    return false;
  }
  return true;
};

export interface RewriteMetricsSummary {
  readonly records: number;
  readonly needsHumanReview: number | null;
  readonly anyHighLeaked: number | null;
  readonly meanUtility: number | null;
  readonly medianUtility: number | null;
  readonly meanLeakageMass: number | null;
}

const present = <T>(values: readonly (T | null)[]): T[] =>
  values.filter((value): value is T => value !== null);

const mean = (values: readonly number[]): number | null => {
  if (!values.length) {
    return null;
  }
  return values.reduce((total, value) => total + value, 0) / values.length;
};

const median = (values: readonly number[]): number | null => {
  if (!values.length) {
    return null;
  }
  const sorted = [...values].sort((a, b) => a - b);
  const middle = Math.floor(sorted.length / 2);
  if (sorted.length % 2) {
    return sorted[middle];
  }
  return (sorted[middle - 1] + sorted[middle]) / 2;
};

/** Null when no record reported the flag, so an absent metric never reads as zero. */
const countTrue = (values: readonly (boolean | null)[]): number | null => {
  const known = present(values);
  if (!known.length) {
    return null;
  }
  return known.filter(Boolean).length;
};

export const summarizeRewriteMetrics = (
  metrics: readonly RewriteMetrics[]
): RewriteMetricsSummary => {
  const utility = present(metrics.map((m) => m.utilityScore));
  return {
    records: metrics.length,
    needsHumanReview: countTrue(metrics.map((m) => m.needsHumanReview)),
    anyHighLeaked: countTrue(metrics.map((m) => m.anyHighLeaked)),
    meanUtility: mean(utility),
    medianUtility: median(utility),
    meanLeakageMass: mean(present(metrics.map((m) => m.leakageMass))),
  };
};
