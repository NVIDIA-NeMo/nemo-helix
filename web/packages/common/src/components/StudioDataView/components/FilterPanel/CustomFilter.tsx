// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilterValue } from '@nemo/common/src/components/DataView';
import type { DataViewColumn } from '@nemo/common/src/components/StudioDataView/components/FilterPanel/types';
import { type SetStateAction, useCallback } from 'react';

export function CustomFilterControl({ column }: { column: DataViewColumn }) {
  const filter = column.columnDef.meta?.filter;
  const value = column.getFilterValue() as FilterValue;
  const setValue = useCallback(
    (v: SetStateAction<FilterValue>) => column.setFilterValue(v),
    [column]
  );

  if (filter?.type !== 'custom') {
    return null;
  }

  return <>{filter.renderFilter({ column, setValue, value })}</>;
}
