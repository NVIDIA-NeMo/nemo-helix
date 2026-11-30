// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilterItem, FilterValue } from '@nemo/common/src/components/DataView/internal';
import { Checkbox, Select, Stack, Text } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

export interface MetadataFilterFieldProps {
  id: string;
  label: string;
  options: FilterItem[];
  /** Checkboxes store `{ [value]: true }`; a single select stores the chosen value. */
  multiple?: boolean;
  value: FilterValue;
  onValueChange: (value: FilterValue) => void;
}

/**
 * Filter on a model's `metadata`, which the platform only fills in for provider-served models,
 * so the field says that checkpoint models never match.
 */
export const MetadataFilterField: FC<MetadataFilterFieldProps> = ({
  id,
  label,
  options,
  multiple,
  value,
  onValueChange,
}) => {
  const selected = typeof value === 'object' ? value : {};
  const toggle = (key: string) => {
    const { [key]: had, ...rest } = selected;
    const next = had ? rest : { ...selected, [key]: true as const };
    onValueChange(Object.keys(next).length > 0 ? next : undefined);
  };

  return (
    <Stack gap="density-md">
      {multiple ? (
        options.map((opt) => (
          <Checkbox
            key={opt.value}
            checked={selected[opt.value] ?? false}
            onCheckedChange={() => toggle(opt.value)}
            slotLabel={opt.label ?? opt.value}
            attributes={{
              CheckboxInput: { id: `model-catalog-${id}-${opt.value}` },
              Label: { htmlFor: `model-catalog-${id}-${opt.value}` },
            }}
          />
        ))
      ) : (
        <Select
          aria-label={label}
          dismissible
          items={options.map((opt) => ({ value: opt.value, children: opt.label ?? opt.value }))}
          value={typeof value === 'string' ? value : ''}
          placeholder="Any"
          onValueChange={(next) => onValueChange(next || undefined)}
        />
      )}
      <Text kind="body/regular/sm" className="text-secondary">
        Only matches models served by a provider.
      </Text>
    </Stack>
  );
};
