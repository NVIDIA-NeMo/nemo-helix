// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetValidationChecks } from '@nemo/common/src/components/FilesetPicker/FilesetValidationChecks';
import type {
  FilesetCheckResult,
  FilesetCheckState,
} from '@nemo/common/src/components/FilesetPicker/validationTypes';
import { Button } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { useEffect, useRef, useState } from 'react';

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
      <div className="max-w-[640px]">
        <Story />
      </div>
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

/** Long unbroken words and paths wrap inside the row rather than overflowing it. */
export const LongWords: Story = {
  args: {
    status: 'settled',
    results: [
      {
        check: {
          id: 'rollout-fields',
          rule: 'Rows carry rollout parameters',
          remedy:
            'Rows are missing rollout fields — each needs a responses_create_params_with_an_unusually_long_field_name_that_never_breaks object and an agent_ref',
          run: () => true,
        },
        state: 'failed',
      },
      {
        check: {
          id: 'training-path',
          rule: 'Includes datasets/customer-support/2026-11-30/training/shard-00001-of-00042/training.jsonl',
          remedy: 'Add the training file.',
          run: () => true,
        },
        state: 'passed',
      },
    ],
  },
};

const RunChecksDemo = () => {
  const [args, setArgs] = useState<{
    status: 'idle' | 'checking' | 'settled';
    results: FilesetCheckResult[];
  }>({ status: 'idle', results: resultsFor() });
  // Only the latest run may settle: a new run, Clear or unmounting cancels the pending one.
  const pending = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const cancelPending = () => clearTimeout(pending.current);
  useEffect(() => cancelPending, []);
  const run = (...states: FilesetCheckState[]) => {
    cancelPending();
    setArgs({ status: 'checking', results: resultsFor() });
    pending.current = setTimeout(
      () => setArgs({ status: 'settled', results: resultsFor(...states) }),
      800
    );
  };
  const clear = () => {
    cancelPending();
    setArgs({ status: 'idle', results: resultsFor() });
  };
  return (
    <div className="flex flex-col gap-4">
      <div className="flex gap-2">
        <Button
          kind="secondary"
          onClick={() =>
            run('failed', 'not-checked', 'not-checked', 'not-checked', 'optional-not-met')
          }
        >
          Pick a failing fileset
        </Button>
        <Button
          kind="secondary"
          onClick={() => run('passed', 'passed', 'passed', 'passed', 'passed')}
        >
          Pick a passing fileset
        </Button>
        <Button kind="tertiary" onClick={clear}>
          Clear
        </Button>
      </div>
      <FilesetValidationChecks status={args.status} results={args.results} />
    </div>
  );
};

/** Starts collapsed; the failed group opens on its own when a run settles with failures. */
export const RunChecks: Story = {
  args: { status: 'idle', results: resultsFor() },
  render: () => <RunChecksDemo />,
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
