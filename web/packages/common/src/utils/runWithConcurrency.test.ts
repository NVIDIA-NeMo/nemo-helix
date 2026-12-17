// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { runWithConcurrency } from '@nemo/common/src/utils/runWithConcurrency';

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

describe('runWithConcurrency', () => {
  it('returns results in input order', async () => {
    const results = await runWithConcurrency(
      [30, 10, 20],
      async (delay) => {
        await new Promise((resolve) => setTimeout(resolve, delay));
        return delay * 2;
      },
      3
    );

    expect(results).toEqual([60, 20, 40]);
  });

  it('never runs more than the given number of workers at once', async () => {
    let inFlight = 0;
    let maxInFlight = 0;

    await runWithConcurrency(
      Array.from({ length: 10 }, (_, index) => index),
      async (item) => {
        inFlight += 1;
        maxInFlight = Math.max(maxInFlight, inFlight);
        await tick();
        inFlight -= 1;
        return item;
      },
      3
    );

    expect(maxInFlight).toBe(3);
  });

  it('returns an empty array without calling the worker for no items', async () => {
    const worker = vi.fn();

    await expect(runWithConcurrency([], worker, 4)).resolves.toEqual([]);
    expect(worker).not.toHaveBeenCalled();
  });

  it('rejects when a worker rejects', async () => {
    await expect(
      runWithConcurrency(
        [1, 2],
        async (item) => {
          if (item === 2) {
            throw new Error('boom');
          }
          return item;
        },
        2
      )
    ).rejects.toThrow('boom');
  });
});
