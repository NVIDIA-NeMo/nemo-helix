// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Run an async worker over an items array with bounded concurrency, preserving
 * input order in the result. Equivalent to Promise.all(items.map(worker)) but
 * with at most `concurrency` workers active at any time.
 */
export const runWithConcurrency = async <T, R>(
  items: T[],
  worker: (item: T) => Promise<R>,
  concurrency: number
): Promise<R[]> => {
  const results: R[] = new Array(items.length);
  let cursor = 0;
  const runOne = async (): Promise<void> => {
    while (true) {
      const i = cursor++;
      if (i >= items.length) {
        return;
      }
      results[i] = await worker(items[i]);
    }
  };
  const lanes = Array.from({ length: Math.min(concurrency, items.length) }, runOne);
  await Promise.all(lanes);
  return results;
};
