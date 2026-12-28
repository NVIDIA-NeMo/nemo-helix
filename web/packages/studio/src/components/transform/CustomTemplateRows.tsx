// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KeyValueRowsEditor } from '@nemo/common/src/components/KeyValueRowsEditor';
import {
  type KeyValueRow,
  withMinimumOneRow,
} from '@nemo/common/src/components/KeyValueRowsEditor/createKeyValueRow';
import { Badge, Flex, Stack, Text } from '@nvidia/foundations-react-core';
import { columnReference } from '@studio/components/transform/template';
import type { FC } from 'react';

export interface CustomTemplateRowsProps {
  rows: readonly KeyValueRow[];
  columns: readonly string[];
  onChange: (rows: KeyValueRow[]) => void;
}

/**
 * The escape hatch behind every preset: the raw `schema_transform` template as a
 * key/template grid. Keys accept dot paths (`inputs.instruction`) and numeric
 * segments (`messages.0.content`) to build nested objects and arrays.
 */
export const CustomTemplateRows: FC<CustomTemplateRowsProps> = ({ rows, columns, onChange }) => (
  <Stack gap="density-md">
    <KeyValueRowsEditor
      aria-label="Custom template"
      rows={rows}
      onChange={(next) => onChange(withMinimumOneRow(next))}
      inputClassName="font-mono"
      keyColumn={{
        header: 'Output key',
        size: '220px',
        placeholder: 'output key',
        getInputLabel: (position) => `Output key ${position}`,
      }}
      valueColumn={{
        header: 'Template',
        placeholder: '{{ column }} or any Jinja2 expression',
        getInputLabel: (position) => `Template for key ${position}`,
      }}
      addLabel="Add Key"
    />

    {columns.length > 0 && (
      <Flex align="center" gap="density-xs" className="min-w-0 flex-wrap">
        <Text kind="body/regular/xs" className="text-muted">
          Available columns:
        </Text>
        {columns.map((column) => (
          <Badge key={column} color="blue" kind="outline">
            {columnReference(column)}
          </Badge>
        ))}
      </Flex>
    )}
  </Stack>
);
