// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getCellStyle,
  getColumnWidths,
} from '@nemo/common/src/components/DataView/internal/hooks/resizeable-columns';
import type { Column } from '@tanstack/react-table';

const makeColumn = (id: string) =>
  ({
    id,
    columnDef: {},
    getIsPinned: () => false,
    getSize: () => 100,
  }) as unknown as Column<unknown, unknown>;

const getReferencedProperty = (id: string) => {
  const { width } = getCellStyle({ column: makeColumn(id), disableAutoSizing: false });
  return /var\((.*?)\)/.exec(String(width))?.[1] ?? '';
};

describe('column sizing', () => {
  it.each([
    'created_at',
    'metadata-eval_config_fileset',
    'evaluator-llm-judge.answers_question',
    'run-0-default/claude-haiku-4-5:20251001',
  ])('reads the width declared for %s through a valid CSS name', (id) => {
    const [declaredProperty] = Object.keys(
      getColumnWidths({ columnSizing: {}, columns: [makeColumn(id)] })
    );
    const referencedProperty = getReferencedProperty(id);

    expect(referencedProperty).toMatch(/^--(?:[\w-]|\\[^\w\s])+$/);
    expect(referencedProperty.replace(/\\(.)/g, '$1')).toBe(declaredProperty);
  });
});
