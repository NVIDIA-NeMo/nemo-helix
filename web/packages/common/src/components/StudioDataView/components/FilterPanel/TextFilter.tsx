// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DebouncedTextInput } from '@nemo/common/src/components/DataView';
import type { DataViewColumn } from '@nemo/common/src/components/StudioDataView/components/FilterPanel/types';
import { useEffect, useRef } from 'react';

export function TextFilterControl({ column }: { column: DataViewColumn }) {
  const filter = column.columnDef.meta?.filter;
  const committedValue = (column.getFilterValue() as string | undefined) ?? '';
  const lastSent = useRef(committedValue);

  useEffect(() => {
    lastSent.current = committedValue;
  }, [committedValue]);

  return (
    <DebouncedTextInput
      data-testid={`column-filter-${column.id}`}
      placeholder={(filter?.type === 'text' && filter.placeholder) || 'Filter'}
      value={committedValue}
      onValueChange={(value) => {
        if (value !== lastSent.current) {
          lastSent.current = value;
          column.setFilterValue(value || undefined);
        }
      }}
      dismissible
      size="medium"
    />
  );
}
