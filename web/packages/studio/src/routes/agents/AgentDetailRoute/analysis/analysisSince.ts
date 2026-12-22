// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { parseISOWithUTCFallback } from '@nemo/common/src/components/RelativeTime/util';

export type SincePreset =
  | 'all'
  | 'periodic-cursor'
  | 'day'
  | 'week'
  | 'two-weeks'
  | 'month'
  | 'custom';

export const DAY_MS = 24 * 60 * 60 * 1000;

const msAgo = (now: Date, ms: number) => new Date(now.getTime() - ms).toISOString();

const monthAgo = (now: Date) => {
  const date = new Date(now);
  date.setDate(1);
  date.setMonth(date.getMonth() - 1);
  const daysInMonth = new Date(date.getFullYear(), date.getMonth() + 1, 0).getDate();
  date.setDate(Math.min(now.getDate(), daysInMonth));
  return date.toISOString();
};

const startOfLocalDay = (date: Date) => {
  const start = new Date(date);
  start.setHours(0, 0, 0, 0);
  return start;
};

interface SinceInputs {
  now: Date;
  periodicCursor?: string;
  custom?: Date;
}

/** The `since` bound a preset sends, or undefined for the full trace history or an unusable input. */
export const sinceFor = (
  preset: SincePreset,
  { now, periodicCursor, custom }: SinceInputs
): string | undefined => {
  switch (preset) {
    case 'periodic-cursor':
      return periodicCursor ? parseISOWithUTCFallback(periodicCursor).toISOString() : undefined;
    case 'day':
      return msAgo(now, DAY_MS);
    case 'week':
      return msAgo(now, 7 * DAY_MS);
    case 'two-weeks':
      return msAgo(now, 14 * DAY_MS);
    case 'month':
      return monthAgo(now);
    case 'custom': {
      if (!custom || Number.isNaN(custom.getTime())) {
        return undefined;
      }
      const start = startOfLocalDay(custom);
      return start <= now ? start.toISOString() : undefined;
    }
    case 'all':
      return undefined;
  }
};
