// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  FilesetCheckResult,
  FilesetCheckState,
  FilesetValidationStatus,
} from '@nemo/common/src/components/FilesetPicker/validationTypes';
import { CheckCircle, Hourglass, IconError, InfoCircle, SubtractCircle } from '@nemo/icons/icons';
import {
  Text,
  TreeNavBranch,
  TreeNavBranchTrigger,
  TreeNavLeaf,
  TreeNavList,
  TreeNavRoot,
} from '@nvidia/foundations-react-core';
import { useState, type FC } from 'react';

export interface FilesetValidationChecksProps {
  status: FilesetValidationStatus;
  results: readonly FilesetCheckResult[];
}

type GroupId = 'failed' | 'passed' | 'not-checked';

interface Appearance {
  icon: typeof CheckCircle;
  iconClass: string;
}

interface RowAppearance extends Appearance {
  /** Carries the state in text, so colour is never the only signal. */
  statusText: string;
  textClass: string;
}

const ROW_APPEARANCE: Record<FilesetCheckState, RowAppearance> = {
  passed: {
    icon: CheckCircle,
    iconClass: 'text-feedback-success',
    statusText: 'Passed',
    textClass: 'text-primary',
  },
  failed: {
    icon: IconError,
    iconClass: 'text-feedback-danger',
    statusText: 'Failed',
    textClass: 'text-primary',
  },
  // An unmet optional check is informational, never an error.
  'optional-not-met': {
    icon: InfoCircle,
    iconClass: 'text-feedback-info',
    statusText: 'Optional, not met',
    textClass: 'text-primary',
  },
  'not-checked': {
    icon: SubtractCircle,
    iconClass: 'text-disabled',
    statusText: 'Not checked yet',
    textClass: 'text-secondary',
  },
};

interface Group extends Appearance {
  id: GroupId;
  label: string;
}

/** The order the design shows the groups in. */
const GROUPS: readonly Group[] = [
  { id: 'passed', label: 'passed', icon: CheckCircle, iconClass: 'text-feedback-success' },
  { id: 'failed', label: 'failed', icon: IconError, iconClass: 'text-feedback-danger' },
  { id: 'not-checked', label: 'not checked yet', icon: SubtractCircle, iconClass: 'text-disabled' },
];

/** An unmet optional check is informational, so it is listed with the passed checks. */
const getGroupId = (state: FilesetCheckState): GroupId => {
  if (state === 'failed') {
    return 'failed';
  }
  return state === 'not-checked' ? 'not-checked' : 'passed';
};

const CheckRow: FC<{ result: FilesetCheckResult }> = ({ result: { check, state } }) => {
  const { icon: Icon, iconClass, statusText, textClass } = ROW_APPEARANCE[state];
  // Failures state the fix; everything else states the rule.
  const message = state === 'failed' || state === 'optional-not-met' ? check.remedy : check.rule;

  return (
    <TreeNavLeaf
      asChild
      className="h-auto min-h-6 cursor-default items-start py-0.5 pl-4 whitespace-normal hover:!bg-transparent"
      slotIcon={<Icon size="16px" variant="fill" className={iconClass} aria-hidden="true" />}
      data-testid={`fileset-check-${check.id}`}
    >
      <div className={textClass}>
        <Text kind="label/regular/md" className="block [overflow-wrap:anywhere] whitespace-normal">
          <span className="sr-only">{statusText}: </span>
          {message}
        </Text>
      </div>
    </TreeNavLeaf>
  );
};

const countLabel = (count: number, label: string): string =>
  `${count} check${count === 1 ? '' : 's'} ${label}`;

/**
 * The list of validation checks for a picked fileset. Renders what `useFilesetValidation` reports.
 */
export const FilesetValidationChecks: FC<FilesetValidationChecksProps> = ({ status, results }) => {
  // The list starts collapsed. When the status or the set of failed checks changes, the failed group
  // opens if there are failures, so new failures are never hidden. Otherwise the user's choice stays.
  const failedKey = [
    status,
    ...results.filter((result) => result.state === 'failed').map((result) => result.check.id),
  ].join('|');
  const [seenFailedKey, setSeenFailedKey] = useState(failedKey);
  const [failedOpen, setFailedOpen] = useState(false);
  if (seenFailedKey !== failedKey) {
    setSeenFailedKey(failedKey);
    setFailedOpen(results.some((result) => result.state === 'failed'));
  }

  if (results.length === 0) {
    return null;
  }

  const groups = GROUPS.map((group) => ({
    ...group,
    rows: results.filter((result) => getGroupId(result.state) === group.id),
  })).filter((group) => group.rows.length > 0);

  const statusMessage =
    status === 'checking'
      ? 'Checking…'
      : status === 'settled'
        ? `Checks finished: ${groups.map(({ label, rows }) => countLabel(rows.length, label)).join(', ')}.`
        : '';

  return (
    <div className="flex flex-col gap-2 rounded-lg bg-surface-sunken px-4 py-3">
      <Text kind="label/semibold/md" className="text-secondary">
        Validation checks
      </Text>
      {/* One live region for the component's whole life, so the outcome of a run is announced
          as well as its start. The settled summary is for screen readers only; the tree shows it. */}
      <div
        role="status"
        className={status === 'checking' ? 'flex min-h-6 items-center gap-2' : 'sr-only'}
      >
        {status === 'checking' && (
          <Hourglass size="16px" variant="fill" className="text-secondary" aria-hidden="true" />
        )}
        <Text kind="label/regular/md" className="text-secondary">
          {statusMessage}
        </Text>
      </div>
      {status === 'checking' ? null : (
        <TreeNavRoot aria-label="Validation checks">
          <TreeNavList>
            {groups.map(({ id, label, icon: Icon, iconClass, rows }) => (
              <TreeNavBranch
                key={id}
                {...(id === 'failed' ? { open: failedOpen, onOpenChange: setFailedOpen } : {})}
              >
                <TreeNavBranchTrigger
                  className="hover:!bg-transparent"
                  slotIcon={
                    <Icon
                      size="16px"
                      variant={id === 'failed' ? 'line' : 'fill'}
                      className={iconClass}
                      aria-hidden="true"
                    />
                  }
                >
                  {countLabel(rows.length, label)}
                </TreeNavBranchTrigger>
                <TreeNavList className="ml-4 border-l border-base">
                  {rows.map((result) => (
                    <CheckRow key={result.check.id} result={result} />
                  ))}
                </TreeNavList>
              </TreeNavBranch>
            ))}
          </TreeNavList>
        </TreeNavRoot>
      )}
    </div>
  );
};
