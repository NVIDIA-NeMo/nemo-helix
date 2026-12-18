// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

export const INTAKE_DEFAULT_LOOKBACK_DAYS = 30;

export interface StartedAtFilterEntry {
  id: 'started_at';
  value: { $gte: string };
}

/**
 * Default window for the intake browse views: telemetry started in the last
 * 30 days. Applied as a visible, clearable column filter so unbounded history
 * is one click away — the intake API itself applies no implicit time bound.
 */
export const makeDefaultStartedAtFilter = (): StartedAtFilterEntry => {
  const from = new Date();
  from.setDate(from.getDate() - INTAKE_DEFAULT_LOOKBACK_DAYS);
  from.setHours(0, 0, 0, 0);
  return { id: 'started_at', value: { $gte: from.toISOString() } };
};

/** Whether a column filter entry is exactly the default (untouched by the user). */
export const isDefaultStartedAtFilter = (
  filter: { id: string; value: unknown },
  defaultFilter: StartedAtFilterEntry
): boolean =>
  filter.id === defaultFilter.id &&
  JSON.stringify(filter.value) === JSON.stringify(defaultFilter.value);
