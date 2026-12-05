// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { SampleRow } from '@nemo/common/src/components/FilesetPicker/fieldMapping';
import { FilesetFieldMapping } from '@nemo/common/src/components/FilesetPicker/FilesetFieldMapping';
import { FilesetValidationChecks } from '@nemo/common/src/components/FilesetPicker/FilesetValidationChecks';
import { storyFileset } from '@nemo/common/src/components/FilesetPicker/storyData';
import { useFieldMapping } from '@nemo/common/src/components/FilesetPicker/useFieldMapping';
import { useFilesetValidation } from '@nemo/common/src/components/FilesetPicker/useFilesetValidation';
import type { FilesetValidationCheck } from '@nemo/common/src/components/FilesetPicker/validationTypes';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { Panel, Stack } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';

/** The Model evaluation example from the design prototype. */
const REQUIRED_COLUMNS = ['input', 'reference'];
const ROWS: SampleRow[] = [{ prompt: 'What is 2 + 2?', completion: '4' }];

const meta = {
  title: 'Studio Common/FilesetPicker/FilesetFieldMapping',
  component: FilesetFieldMapping,
  args: {
    active: true,
    title: 'Field mapping',
    helpText:
      'input holds the prompt sent to the model and reference holds the answer to score against.',
    requiredColumns: REQUIRED_COLUMNS,
    columns: ['prompt', 'completion'],
    rows: ROWS,
    mapping: {},
    onChange: () => undefined,
  },
  decorators: [
    (Story) => (
      <Panel className="max-w-[640px]">
        <Story />
      </Panel>
    ),
  ],
} satisfies Meta<typeof FilesetFieldMapping>;

export default meta;
type Story = StoryObj<typeof meta>;

/** Nothing is selected yet. Hover or focus a field with a column to preview its first-row value. */
export const Unmapped: Story = {};

export const PartiallyMapped: Story = {
  args: { mapping: { input: 'prompt' } },
};

export const FullyMapped: Story = {
  args: { mapping: { input: 'prompt', reference: 'completion' } },
};

/** `input` matched a file column by name, so only `reference` needs a choice. */
export const AutoSelectedOneMissing: Story = {
  args: {
    columns: ['input', 'completion'],
    rows: [{ input: 'What is 2 + 2?', completion: '4' }],
    mapping: { input: 'input' },
  },
};

/** The chosen column is missing from some sampled rows, so its field asks for another one. */
export const PartialColumn: Story = {
  args: {
    rows: [{ prompt: 'What is 2 + 2?', completion: '4' }, { prompt: 'What is 3 + 3?' }],
    mapping: { input: 'prompt', reference: 'completion' },
  },
};

export const NoColumns: Story = {
  args: { columns: [], rows: [] },
};

export const LoadingColumns: Story = {
  args: { columns: [], rows: undefined, isLoadingRows: true },
};

const FILESET = storyFileset('eval-data', 'dataset', 'local');
const FILE: FilesetFileOutput = {
  path: 'eval.csv',
  size: 2048,
  file_ref: 'eval.csv',
  file_url: 'eval.csv',
};

const columnCheck = (column: string): FilesetValidationCheck => ({
  id: `${column}-col`,
  column,
  rule: `Has ${column === 'input' ? 'an' : 'a'} ${column} column`,
  remedy: `Add or map ${column === 'input' ? 'an' : 'a'} ${column} column.`,
  run: ({ rows, resolveColumn }) => rows.every((row) => (resolveColumn(column) ?? '') in row),
});

const CHECKS = REQUIRED_COLUMNS.map(columnCheck);
const readSampleRows = async () => ROWS;

function WithChecksHarness() {
  const fieldMapping = useFieldMapping({
    requiredColumns: REQUIRED_COLUMNS,
    fileset: FILESET,
    file: FILE,
    readSampleRows,
  });
  const validation = useFilesetValidation({
    checks: CHECKS,
    fileset: FILESET,
    files: [FILE],
    file: FILE,
    rows: fieldMapping.rows,
    mapping: fieldMapping.mapping,
  });
  return (
    <Stack gap="density-lg">
      <FilesetFieldMapping
        {...meta.args}
        active={fieldMapping.active}
        columns={fieldMapping.columns}
        rows={fieldMapping.rows}
        isLoadingRows={fieldMapping.isLoadingRows}
        mapping={fieldMapping.mapping}
        onChange={fieldMapping.setColumn}
      />
      <FilesetValidationChecks status={validation.status} results={validation.results} />
    </Stack>
  );
}

/** The real hooks: map `input` then `reference` and watch the checks go from needing mapping to passed. */
export const WithValidationChecks: Story = {
  render: () => <WithChecksHarness />,
};
