// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetValidationChecks } from '@nemo/common/src/components/FilesetPicker/FilesetValidationChecks';
import type {
  FilesetCheckResult,
  FilesetCheckState,
} from '@nemo/common/src/components/FilesetPicker/validationTypes';
import { Panel } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';

/** The Fine-tuning example from the design prototype. */
const CHECKS = [
  {
    id: 'training-file',
    rule: 'Includes a training file named training.jsonl',
    remedy: 'Add a file named training.jsonl to the dataset.',
  },
  {
    id: 'format',
    rule: 'Every line is a valid JSON object',
    remedy: 'Fix the lines that are not valid JSON, or remove them.',
  },
  {
    id: 'schema',
    rule: 'Rows match a supported chat or prompt/completion schema',
    remedy: 'Rename the fields to match a supported schema.',
  },
  {
    id: 'encoding',
    rule: 'Files use UTF-8 encoding',
    remedy: 'Re-save the file as UTF-8.',
  },
  {
    id: 'validation-file',
    rule: 'Includes a validation file named validation.jsonl',
    remedy: 'Add validation.jsonl, or let Studio split the training file automatically.',
    optional: true,
  },
] as const;

const resultsFor = (...states: FilesetCheckState[]): FilesetCheckResult[] =>
  CHECKS.map((check, index) => ({
    check: { ...check, run: () => true },
    state: states[index] ?? 'not-checked',
  }));

const meta = {
  title: 'Studio Common/FilesetPicker/FilesetValidationChecks',
  component: FilesetValidationChecks,
  decorators: [
    (Story) => (
      <Panel className="max-w-[640px]">
        <Story />
      </Panel>
    ),
  ],
} satisfies Meta<typeof FilesetValidationChecks>;

export default meta;
type Story = StoryObj<typeof meta>;

/** Nothing is selected. Every check is listed so users can read the requirements up front. */
export const NotCheckedYet: Story = {
  args: { status: 'idle', results: resultsFor() },
};

export const Checking: Story = {
  args: { status: 'checking', results: resultsFor() },
};

export const AllPassed: Story = {
  args: {
    status: 'settled',
    results: resultsFor('passed', 'passed', 'passed', 'passed', 'passed'),
  },
};

/** The training file is missing, so the checks that need it stay "not checked yet". */
export const FailedWithUnchecked: Story = {
  args: {
    status: 'settled',
    results: resultsFor('failed', 'not-checked', 'not-checked', 'not-checked', 'optional-not-met'),
  },
};

export const MultipleFailures: Story = {
  args: {
    status: 'settled',
    results: resultsFor('passed', 'failed', 'failed', 'passed', 'passed'),
  },
};

/** The info-styled row sits in the passed group and does not block validity. */
export const OptionalNotMet: Story = {
  args: {
    status: 'settled',
    results: resultsFor('passed', 'passed', 'passed', 'passed', 'optional-not-met'),
  },
};

/** A required column has no source column mapped, so its check was not run. */
export const NeedsMapping: Story = {
  args: {
    status: 'settled',
    results: resultsFor('passed', 'needs-mapping', 'needs-mapping', 'not-checked', 'passed'),
  },
};

export const FailedAndNeedsMapping: Story = {
  args: {
    status: 'settled',
    results: resultsFor('passed', 'failed', 'needs-mapping', 'not-checked', 'passed'),
  },
};
