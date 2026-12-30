// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  createKeyValueRow,
  type KeyValueRow,
} from '@nemo/common/src/components/KeyValueRowsEditor/createKeyValueRow';
import { Add } from '@nemo/icons/icons';
import {
  KeyValueEditor,
  KeyValueEditorAddButton,
  type KeyValueEditorProps,
  KeyValueEditorRemoveButton,
  KeyValueEditorRow,
  TextInput,
} from '@nvidia/foundations-react-core';
import type { FC, ReactNode } from 'react';

export interface KeyValueRowsColumn {
  header?: ReactNode;
  size?: string;
  placeholder?: string;
  getInputLabel?: (position: number) => string;
}

export interface KeyValueRowsEditorProps extends Pick<
  KeyValueEditorProps,
  'aria-label' | 'density' | 'slotDescription' | 'slotHeading'
> {
  rows: readonly KeyValueRow[];
  onChange: (rows: KeyValueRow[]) => void;
  keyColumn?: KeyValueRowsColumn;
  valueColumn?: KeyValueRowsColumn;
  addLabel?: string;
  disabled?: boolean;
  inputClassName?: string;
}

export const KeyValueRowsEditor: FC<KeyValueRowsEditorProps> = ({
  rows,
  onChange,
  keyColumn,
  valueColumn,
  addLabel = 'Add',
  disabled,
  inputClassName,
  ...editorProps
}) => {
  const getKeyLabel = keyColumn?.getInputLabel ?? ((position) => `Key ${position}`);
  const getValueLabel = valueColumn?.getInputLabel ?? ((position) => `Value ${position}`);

  const updateRow = (id: string, patch: Partial<Omit<KeyValueRow, 'id'>>) => {
    onChange(rows.map((row) => (row.id === id ? { ...row, ...patch } : row)));
  };

  return (
    <KeyValueEditor
      {...editorProps}
      columns={[
        { children: keyColumn?.header ?? 'Key', size: keyColumn?.size },
        { children: valueColumn?.header ?? 'Value', size: valueColumn?.size },
      ]}
      slotFooter={
        <KeyValueEditorAddButton
          type="button"
          disabled={disabled}
          onClick={() => onChange([...rows, createKeyValueRow()])}
        >
          <Add aria-hidden />
          {addLabel}
        </KeyValueEditorAddButton>
      }
    >
      {rows.map((row, index) => (
        <KeyValueEditorRow key={row.id}>
          <TextInput
            className={inputClassName}
            aria-label={getKeyLabel(index + 1)}
            placeholder={keyColumn?.placeholder}
            value={row.key}
            disabled={disabled}
            onValueChange={(key) => updateRow(row.id, { key })}
          />
          <TextInput
            className={inputClassName}
            aria-label={getValueLabel(index + 1)}
            placeholder={valueColumn?.placeholder}
            value={row.value}
            disabled={disabled}
            onValueChange={(value) => updateRow(row.id, { value })}
          />
          <KeyValueEditorRemoveButton
            type="button"
            aria-label={`Remove row ${index + 1}`}
            disabled={disabled}
            onClick={() => onChange(rows.filter(({ id }) => id !== row.id))}
          />
        </KeyValueEditorRow>
      ))}
    </KeyValueEditor>
  );
};
