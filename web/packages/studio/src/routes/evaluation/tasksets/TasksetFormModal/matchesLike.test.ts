// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { matchesLike } from '@studio/routes/evaluation/tasksets/TasksetFormModal/matchesLike';

describe('matchesLike', () => {
  it.each([
    ['', 'parse-json', true],
    ['JSON', 'parse-json', true],
    ['  json ', 'parse-json', true],
    ['yaml', 'parse-json', false],
    ['e_j', 'parse-json', true],
    ['json_', 'parse-json', false],
    ['parse%son', 'parse-json', true],
    ['json%parse', 'parse-json', false],
    ['p%%n', 'parse-json', true],
    ['%', 'parse-json', true],
    ['aba%ba', 'ababa', true],
    ['aba%aba', 'ababa', false],
    ['v1.0', 'task-v1.0', true],
    ['v1.0', 'task-v1-0', false],
  ])('matches %j against %j: %j', (term, value, expected) => {
    expect(matchesLike(term, value)).toBe(expected);
  });

  it('stays fast when many wildcards do not match', () => {
    const start = performance.now();
    expect(matchesLike(`${'%a'.repeat(6)}%b`, 'a'.repeat(50))).toBe(false);
    expect(performance.now() - start).toBeLessThan(500);
  });
});
