// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelFilterOption } from '@nemo/common/src/api/models/modelFilters';
import { Select, type SelectEntry } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

interface ModelFilterSelectProps {
  name: string;
  label: string;
  values?: readonly string[];
  options: ModelFilterOption[];
  items?: SelectEntry[];
  placeholder: string;
  className?: string;
  listSelected?: boolean;
  disabled?: boolean;
  onChange: (values: string[]) => void;
}

const selectionSummary = (
  selected: readonly string[],
  options: ModelFilterOption[],
  placeholder: string,
  listSelected: boolean
): string => {
  if (selected.length === 0) {
    return placeholder;
  }
  const labels = selected.map(
    (value) => options.find((option) => option.value === value)?.label ?? value
  );
  if (labels.length === 1 || listSelected) {
    return labels.join(', ');
  }
  return `${placeholder} · ${labels.length}`;
};

export const toItems = (options: ModelFilterOption[]) =>
  options.map((option) => ({ value: option.value, children: option.label }));

export const ModelFilterSelect: FC<ModelFilterSelectProps> = ({
  name,
  label,
  values = [],
  options,
  items,
  placeholder,
  className = 'min-w-0',
  listSelected = false,
  disabled,
  onChange,
}) => (
  <Select
    className={className}
    size="small"
    multiple
    placeholder={placeholder}
    value={[...values]}
    disabled={disabled}
    onValueChange={onChange}
    renderValue={(selected) => selectionSummary(selected, options, placeholder, listSelected)}
    items={items ?? toItems(options)}
    attributes={{
      SelectTrigger: {
        'aria-label': label,
        ['data-testid' as never]: `model-filter-${name}`,
      },
    }}
  />
);
