// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilterItem, FilterValue } from '@nemo/common/src/components/DataView';
import type { JSX } from 'react';

interface CustomFilterConfig {
  label: string;
  /** Labels for the applied-filter chip; `renderFilter` renders its own controls. */
  options: FilterItem[];
  renderFilter: (props: {
    setValue: (value: FilterValue) => void;
    value: FilterValue;
  }) => JSX.Element;
}

export const customFilter = (
  config: CustomFilterConfig
): CustomFilterConfig & { type: 'custom' } => ({
  type: 'custom',
  ...config,
});
