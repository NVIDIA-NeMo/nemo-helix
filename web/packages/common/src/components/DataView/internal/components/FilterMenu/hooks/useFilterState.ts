// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useCallback, useEffect, useState } from 'react';

import type { FilterValue, MultiState } from '../types';

export function useFilterState(currentValue: unknown) {
  const [value, setValue] = useState<FilterValue>(currentValue as FilterValue);
  const serialized = JSON.stringify(currentValue);

  useEffect(() => {
    setValue(currentValue as FilterValue);
    // oxlint-disable-next-line react-hooks/exhaustive-deps -- TODO(lint-migration)
  }, [serialized]);

  const onMultiValueChange = useCallback((value: string) => {
    setValue((_prev) => {
      const prev = (_prev as MultiState | undefined) ?? {};
      if (prev[value]) {
        const { [value]: _, ...rest } = prev;
        return rest;
      }
      return { ...prev, [value]: true };
    });
  }, []);

  return {
    onChange: setValue,
    onMultiValueChange,
    value,
  };
}
