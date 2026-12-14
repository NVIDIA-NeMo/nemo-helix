// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type FieldMapping,
  getColumnPreview,
  isPartialColumn,
  type SampleRow,
} from '@nemo/common/src/components/FilesetPicker/fieldMapping';
import { Badge, FormField, Select, Stack, Text, Tooltip } from '@nvidia/foundations-react-core';
import { type FC, type ReactNode, useId, useState } from 'react';

export interface FilesetFieldMappingProps {
  /** A file is chosen and the form declares required columns (from useFieldMapping). Inactive renders nothing. */
  active: boolean;
  /** Section title, supplied by the form, e.g. 'Field mapping'. */
  title: ReactNode;
  /** Form-supplied help text under the title. */
  helpText: ReactNode;
  requiredColumns: readonly string[];
  /** Columns detected in the file. */
  columns: readonly string[];
  /** Sample rows (undefined while loading). */
  rows: readonly SampleRow[] | undefined;
  isLoadingRows?: boolean;
  /** Effective required->source pairs. */
  mapping: FieldMapping;
  onChange: (requiredColumn: string, sourceColumn: string) => void;
}

/** Value of the disabled placeholder option. It never equals a column, so it is never selected. */
const PLACEHOLDER_VALUE = '\u0000placeholder';

/** The first row's value of `column`, for a tooltip. */
const ColumnPreview: FC<{ rows: readonly SampleRow[] | undefined; column: string }> = ({
  rows,
  column,
}) => {
  const { heading, text } = getColumnPreview(rows ?? [], column);
  return (
    <Stack gap="density-xxs" className="max-w-[320px]">
      <Text kind="label/semibold/sm">{heading}</Text>
      <Text kind="body/regular/sm" className="break-words">
        {text}
      </Text>
    </Stack>
  );
};

/** A key path such as `dataset.prompt`: the parent keys muted, the final key at full strength. */
const KeyPath: FC<{ path: string }> = ({ path }) => {
  const keys = path.split('.');
  const last = keys.pop();
  return (
    // One name for assistive tech, so the split styling does not read as separate words.
    <span aria-label={path}>
      {keys.length > 0 ? <span className="text-placeholder">{`${keys.join('.')}.`}</span> : null}
      {last}
    </span>
  );
};

type FieldProps = Omit<
  FilesetFieldMappingProps,
  'active' | 'title' | 'helpText' | 'requiredColumns' | 'mapping'
> & { requiredColumn: string; sourceColumn: string | undefined };

const MappingField: FC<FieldProps> = ({
  requiredColumn,
  sourceColumn,
  columns,
  rows,
  isLoadingRows,
  onChange,
}) => {
  const [open, setOpen] = useState(false);
  // The option the pointer or keyboard is on, whose preview shows.
  const [previewed, setPreviewed] = useState<string | null>(null);
  // Whether the pointer or focus is on the closed field, whose preview shows only while closed.
  const [fieldHovered, setFieldHovered] = useState(false);
  // Anchor names are document-wide, so each option's must be unique to its field and column.
  const anchorPrefix = `--field-mapping-${useId().replaceAll(':', '')}`;

  const items =
    columns.length > 0
      ? columns.map((column, index) => ({
          value: column,
          children: (
            <Tooltip
              side="bottom"
              // Anchor on the whole option row, so the preview centres on it with room around it.
              positionAnchor={`${anchorPrefix}-${index}`}
              // The preview must never catch the pointer, or it blocks moving down the menu.
              className="pointer-events-none"
              open={previewed === column}
              slotContent={<ColumnPreview rows={rows} column={column} />}
            >
              <span>
                <KeyPath path={`dataset.${column}`} />
              </span>
            </Tooltip>
          ),
          attributes: {
            SelectItem: {
              style: { anchorName: `${anchorPrefix}-${index}` },
              onFocus: () => setPreviewed(column),
              onBlur: () => setPreviewed(null),
              onPointerEnter: () => setPreviewed(column),
              onPointerLeave: () => setPreviewed(null),
            },
          },
        }))
      : [
          {
            value: PLACEHOLDER_VALUE,
            disabled: true,
            children: isLoadingRows ? 'Loading columns\u2026' : 'No columns detected',
          },
        ];

  return (
    <FormField
      slotLabel={
        <Badge kind="solid" color="gray">
          <span className="sr-only">Source column for </span>
          {requiredColumn}
        </Badge>
      }
      labelPosition="left"
      slotHelp={
        sourceColumn && rows && isPartialColumn(rows, sourceColumn)
          ? 'This column is missing from some sampled rows. Choose a column present in every row.'
          : undefined
      }
    >
      <Tooltip
        open={fieldHovered && !open && !!sourceColumn}
        onOpenChange={setFieldHovered}
        slotContent={sourceColumn && <ColumnPreview rows={rows} column={sourceColumn} />}
      >
        <Select
          items={items}
          value={sourceColumn ?? ''}
          onValueChange={(column: string) => onChange(requiredColumn, column)}
          onOpenChange={(next) => {
            setOpen(next);
            setPreviewed(null);
          }}
          placeholder="Select a column"
          // The trigger would otherwise reuse the selected item, tooltip included, and show it twice.
          renderValue={(column: string) => (column ? <KeyPath path={`dataset.${column}`} /> : null)}
        />
      </Tooltip>
    </FormField>
  );
};

/**
 * Lets the user pick which file column feeds each column the form requires. Renders what
 * `useFieldMapping` reports and leaves the mapping to its owner.
 */
export const FilesetFieldMapping: FC<FilesetFieldMappingProps> = ({
  active,
  title,
  helpText,
  requiredColumns,
  mapping,
  ...fieldProps
}) => {
  if (!active) {
    return null;
  }
  return (
    <Stack gap="density-md">
      <Stack gap="density-xxs">
        <Text kind="label/semibold/md">{title}</Text>
        <Text kind="body/regular/sm" className="text-secondary">
          {helpText}
        </Text>
      </Stack>
      {requiredColumns.map((requiredColumn) => (
        <MappingField
          key={requiredColumn}
          requiredColumn={requiredColumn}
          sourceColumn={
            Object.hasOwn(mapping, requiredColumn) ? mapping[requiredColumn] : undefined
          }
          {...fieldProps}
        />
      ))}
    </Stack>
  );
};
