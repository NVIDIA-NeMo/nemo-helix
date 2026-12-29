// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { snakeCaseToTitleCase } from '@nemo/common/src/utils/formatters';
import { Add } from '@nemo/icons/icons';
import {
  KeyValueEditor,
  KeyValueEditorAddButton,
  KeyValueEditorDragHandle,
  type KeyValueEditorMove,
  KeyValueEditorRemoveButton,
  KeyValueEditorRow,
  KeyValueEditorRowMenu,
  SegmentedControl,
  SelectContent,
  SelectItem,
  SelectListbox,
  SelectRoot,
  SelectTrigger,
  Text,
} from '@nvidia/foundations-react-core';
import {
  DEFAULT_SORT,
  EVALUATOR_PREFIX,
  STATIC_FIELDS,
  evaluatorField,
  evaluatorNameOf,
  formatSortList,
  isEvaluatorField,
  parseSortList,
} from '@studio/components/DefaultSortControl/util';
import { type FC, useState } from 'react';

/**
 * A group's **default sort**: a comma-separated, ordered list of `sort`-param fields (e.g.
 * `-cost_usd.mean,latency_ms.mean`) the client applies as the experiments list's `sort` param on load.
 * The first field is the primary sort; the rest break ties. Always set (defaults to `-created_at`);
 * each field is any the experiments list can sort by, matching the sort/filter API grammar.
 */

interface SortEntry {
  field: string;
  desc: boolean;
}

interface SortRow extends SortEntry {
  id: number;
}

let lastRowId = 0;

const createRow = (entry: SortEntry): SortRow => {
  lastRowId += 1;
  return { ...entry, id: lastRowId };
};

const parseEntries = (value: string): SortEntry[] => {
  const parsed = parseSortList(value);
  return parsed.length ? parsed : parseSortList(DEFAULT_SORT);
};

interface SortFieldRowProps {
  field: string;
  desc: boolean;
  position: number;
  count: number;
  /** Evaluator names to offer as first-class options (union of discovered + currently-selected). */
  evaluators: string[];
  disabled?: boolean;
  onFieldChange: (field: string) => void;
  onDescChange: (desc: boolean) => void;
  onMove: (move: KeyValueEditorMove) => void;
  onRemove: () => void;
}

const SortFieldRow: FC<SortFieldRowProps> = ({
  field,
  desc,
  position,
  count,
  evaluators,
  disabled,
  onFieldChange,
  onDescChange,
  onMove,
  onRemove,
}) => {
  // Map a stored field to the Select's option value (static id or `evaluator:<name>`).
  const selectValueFor = (f: string): string =>
    STATIC_FIELDS.some((s) => s.value === f) ? f : `${EVALUATOR_PREFIX}${evaluatorNameOf(f)}`;

  const labelForOption = (optionValue: string): string => {
    const staticField = STATIC_FIELDS.find((f) => f.value === optionValue);
    if (staticField) {
      return staticField.label;
    }
    return `Avg ${snakeCaseToTitleCase(optionValue.slice(EVALUATOR_PREFIX.length))}`;
  };

  const onSelectField = (selected: string) => {
    if (selected.startsWith(EVALUATOR_PREFIX)) {
      onFieldChange(evaluatorField(selected.slice(EVALUATOR_PREFIX.length)));
    } else {
      onFieldChange(selected);
    }
  };

  const index = position - 1;

  return (
    <KeyValueEditorRow>
      <KeyValueEditorDragHandle aria-label={`Move row ${position}`} disabled={disabled} />
      <SelectRoot value={selectValueFor(field)} onValueChange={onSelectField} disabled={disabled}>
        <SelectTrigger
          placeholder="Select field"
          aria-label={`Sort field ${position}`}
          renderValue={(v) => (typeof v === 'string' && v ? labelForOption(v) : undefined)}
        />
        <SelectContent className="w-(--radix-popper-anchor-width)">
          <SelectListbox>
            {STATIC_FIELDS.map((f) => (
              <SelectItem key={f.value} value={f.value}>
                {f.label}
              </SelectItem>
            ))}
            {evaluators.map((name) => (
              <SelectItem key={name} value={`${EVALUATOR_PREFIX}${name}`}>
                {`Avg ${snakeCaseToTitleCase(name)}`}
              </SelectItem>
            ))}
          </SelectListbox>
        </SelectContent>
      </SelectRoot>

      <SegmentedControl
        aria-label={`Sort direction ${position}`}
        className="h-full py-[3px]"
        value={desc ? 'desc' : 'asc'}
        onValueChange={(d: string) => onDescChange(d === 'desc')}
        items={[
          { value: 'asc', children: 'Asc', disabled },
          { value: 'desc', children: 'Desc', disabled },
        ]}
      />

      <KeyValueEditorRemoveButton
        type="button"
        aria-label={`Remove row ${position}`}
        disabled={disabled || count <= 1}
        onClick={onRemove}
      />

      <KeyValueEditorRowMenu
        aria-label={`Actions for row ${position}`}
        disabled={disabled}
        items={[
          {
            children: 'Move up',
            disabled: index === 0,
            onSelect: () => onMove({ from: index, to: index - 1 }),
          },
          {
            children: 'Move down',
            disabled: position === count,
            onSelect: () => onMove({ from: index, to: index + 1 }),
          },
        ]}
      />
    </KeyValueEditorRow>
  );
};

export interface DefaultSortControlProps {
  value: string;
  onChange: (next: string) => void;
  /** Known evaluator names to offer as first-class options (edit modal). Empty at create time. */
  evaluatorOptions?: string[];
  disabled?: boolean;
}

export const DefaultSortControl: FC<DefaultSortControlProps> = ({
  value,
  onChange,
  evaluatorOptions = [],
  disabled,
}) => {
  const [rows, setRows] = useState(() => parseEntries(value).map(createRow));

  const entries = parseEntries(value);
  if (formatSortList(entries) !== formatSortList(rows)) {
    setRows(entries.map(createRow));
  }

  // Keep every currently-selected evaluator selectable even if it wasn't among the discovered options
  // (e.g. a saved sort whose evaluator isn't in the sampled experiments), so it stays visible.
  const selectedEvaluators = rows
    .filter((row) => isEvaluatorField(row.field))
    .map((row) => evaluatorNameOf(row.field));
  const evaluators = Array.from(new Set([...evaluatorOptions, ...selectedEvaluators]));

  const updateRows = (next: SortRow[]) => {
    setRows(next);
    onChange(formatSortList(next));
  };

  const updateRow = (id: number, patch: Partial<SortEntry>) => {
    updateRows(rows.map((row) => (row.id === id ? { ...row, ...patch } : row)));
  };

  const moveRow = ({ from, to }: KeyValueEditorMove) => {
    if (disabled) {
      return;
    }
    updateRows(rows.toSpliced(from, 1).toSpliced(to, 0, rows[from]));
  };

  const addRow = () => {
    // Default the new row to a static field not already used, so it isn't a duplicate of an existing row.
    const used = new Set(rows.map((row) => row.field));
    const nextField =
      STATIC_FIELDS.find((f) => !used.has(f.value))?.value ?? STATIC_FIELDS[0].value;
    updateRows([...rows, createRow({ field: nextField, desc: true })]);
  };

  return (
    <KeyValueEditor
      columns={[{ children: 'Field' }, { children: 'Direction', size: 'auto' }]}
      onRowMove={moveRow}
      slotHeading={
        <Text kind="label/bold/sm" className="text-secondary">
          Default Sort
        </Text>
      }
      slotDescription="Sets the default sort order for all users when they open this group. The first field is the primary sort; add more fields to break ties."
      slotFooter={
        <KeyValueEditorAddButton type="button" onClick={addRow} disabled={disabled}>
          <Add aria-hidden />
          Add Sort Field
        </KeyValueEditorAddButton>
      }
    >
      {rows.map((row, index) => (
        <SortFieldRow
          key={row.id}
          field={row.field}
          desc={row.desc}
          position={index + 1}
          count={rows.length}
          evaluators={evaluators}
          disabled={disabled}
          onFieldChange={(field) => updateRow(row.id, { field })}
          onDescChange={(desc) => updateRow(row.id, { desc })}
          onMove={moveRow}
          onRemove={() => updateRows(rows.filter(({ id }) => id !== row.id))}
        />
      ))}
    </KeyValueEditor>
  );
};
