// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Trial } from '@studio/routes/agents/AgentOptimizationDetailRoute/studyResults';

/** Sort id prefix for the one-column-per-objective metric columns. */
export const METRIC_SORT_PREFIX = 'metric:';

/** Sort id prefix for the one-column-per-parameter columns. */
export const PARAM_SORT_PREFIX = 'param:';

export const formatParamValue = (value: string): string => {
  const parsed = Number(value);
  if (value.trim() === '' || Number.isNaN(parsed) || Number.isInteger(parsed)) {
    return value;
  }
  const rounded = Number(parsed.toFixed(3));
  return rounded === 0 ? value : String(rounded);
};

export const paramValue = (trial: Trial, name: string): string | undefined =>
  trial.params.find((param) => param.name === name)?.value;

/** Longer than a table cell shows whole. */
const TEXT_PREVIEW_LENGTH = 60;

/** A value too long or multi-line to read in a cell, such as a prompt. */
export const isTextValue = (value: string): boolean =>
  value.includes('\n') || value.length > TEXT_PREVIEW_LENGTH;
