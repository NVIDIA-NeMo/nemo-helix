// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  numberRangeFilterFn,
  type NumberRangeFilterValue,
} from '@nemo/common/src/components/StudioDataView/utils/numberRangeFilter';
import type { Row } from '@tanstack/react-table';

const matches = (rowValue: unknown, range: NumberRangeFilterValue) =>
  numberRangeFilterFn(
    { getValue: () => rowValue } as unknown as Row<unknown>,
    'value',
    range,
    () => {}
  );

describe('numberRangeFilterFn', () => {
  it.each<[unknown, NumberRangeFilterValue, boolean]>([
    [50, { $gte: 10, $lte: 100 }, true],
    [10, { $gte: 10, $lte: 100 }, true],
    [100, { $gte: 10, $lte: 100 }, true],
    [5, { $gte: 10 }, false],
    [200, { $lte: 100 }, false],
    [9999, { $gte: 10 }, true],
    [-5, { $lte: 100 }, true],
    [undefined, { $gte: 10 }, false],
    ['50', { $gte: 10 }, false],
  ])('matches %s against %o: %s', (rowValue, range, expected) => {
    expect(matches(rowValue, range)).toBe(expected);
  });

  it.each<[NumberRangeFilterValue | undefined, boolean]>([
    [{ $gte: 0 }, false],
    [{ $lte: 100 }, false],
    [{ $gte: 10, $lte: 100 }, false],
    [{}, true],
    [undefined, true],
  ])('clears the filter for %o: %s', (range, expected) => {
    expect(numberRangeFilterFn.autoRemove(range)).toBe(expected);
  });
});
