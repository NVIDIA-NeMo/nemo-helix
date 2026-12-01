// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  FilesetCheckResult,
  FilesetCheckState,
  FilesetValidationStatus,
} from '@nemo/common/src/components/FilesetPicker/validationTypes';
import { CheckCircle, IconError, InfoCircle, SubtractCircle } from '@nemo/icons/icons';
import { Accordion, Flex, Spinner, Stack, Text } from '@nvidia/foundations-react-core';
import type { FC, ReactNode } from 'react';

export interface FilesetValidationChecksProps {
  status: FilesetValidationStatus;
  results: readonly FilesetCheckResult[];
}

type GroupId = 'failed' | 'passed' | 'not-checked';

/** The order the design shows them in. The failed group is the one that opens by default. */
const GROUP_ORDER: readonly GroupId[] = ['passed', 'failed', 'not-checked'];

/** An unmet optional check is informational, so it is listed with the passed checks. */
const getGroupId = (state: FilesetCheckState): GroupId => {
  if (state === 'failed') {
    return 'failed';
  }
  return state === 'not-checked' ? 'not-checked' : 'passed';
};

const GROUP_LABEL: Record<GroupId, string> = {
  failed: 'failed',
  passed: 'passed',
  'not-checked': 'not checked yet',
};

const STATE_TEXT: Record<FilesetCheckState, string> = {
  passed: 'Passed:',
  failed: 'Failed:',
  'optional-not-met': 'Not met (optional):',
  'not-checked': 'Not checked yet:',
};

const ICON_SIZE = { width: 16, height: 16, 'aria-hidden': true } as const;

/** Filled icons, as in the design. Meaning is also carried by screen-reader text, never colour alone. */
const StateIcon: FC<{ state: FilesetCheckState }> = ({ state }) => {
  switch (state) {
    case 'passed':
      return <CheckCircle variant="fill" className="text-feedback-success" {...ICON_SIZE} />;
    case 'failed':
      return <IconError variant="fill" className="text-feedback-danger" {...ICON_SIZE} />;
    case 'optional-not-met':
      return <InfoCircle variant="fill" className="text-feedback-info" {...ICON_SIZE} />;
    default:
      return <SubtractCircle variant="fill" className="text-secondary" {...ICON_SIZE} />;
  }
};

/** The failed heading uses the outline diamond; the others match their rows. */
const GroupIcon: FC<{ groupId: GroupId }> = ({ groupId }) => {
  switch (groupId) {
    case 'passed':
      return <CheckCircle variant="fill" className="text-feedback-success" {...ICON_SIZE} />;
    case 'failed':
      return <IconError variant="line" className="text-feedback-danger" {...ICON_SIZE} />;
    default:
      return <SubtractCircle variant="fill" className="text-secondary" {...ICON_SIZE} />;
  }
};

const CheckRow: FC<{ result: FilesetCheckResult }> = ({ result: { check, state } }) => {
  // A failed (or unmet optional) row tells the user how to fix it; the others restate the rule.
  const message = state === 'failed' || state === 'optional-not-met' ? check.remedy : check.rule;
  return (
    <Flex align="start" gap="density-sm" data-testid={`fileset-check-${check.id}`}>
      <span className="mt-[2px] shrink-0">
        <StateIcon state={state} />
      </span>
      <Text kind="body/regular/md">
        <span className="sr-only">{STATE_TEXT[state]} </span>
        {message}
      </Text>
    </Flex>
  );
};

/** The "Validation checks" title sits above the list in every state, including while checking. */
const TitledList: FC<{ children: ReactNode }> = ({ children }) => (
  <Stack gap="density-sm">
    <Text kind="body/regular/md" className="text-secondary">
      Validation checks
    </Text>
    {children}
  </Stack>
);

const countLabel = (count: number, groupId: GroupId): string =>
  `${count} check${count === 1 ? '' : 's'} ${GROUP_LABEL[groupId]}`;

/**
 * The list of validation checks for a picked fileset. Renders what `useFilesetValidation` reports.
 */
export const FilesetValidationChecks: FC<FilesetValidationChecksProps> = ({ status, results }) => {
  if (results.length === 0) {
    return null;
  }

  if (status === 'checking') {
    // The Spinner is itself the `role="status"` element, so don't wrap it in a second one.
    return (
      <TitledList>
        <Spinner size="small" description="Checking…" />
      </TitledList>
    );
  }

  const groups = GROUP_ORDER.map((groupId) => ({
    groupId,
    rows: results.filter((result) => getGroupId(result.state) === groupId),
  })).filter((group) => group.rows.length > 0);

  // Only the failed group opens by default. With nothing checked yet there is no failed group, so
  // open the list instead; otherwise the requirements users should read up front would be hidden.
  const defaultOpen: string[] = groups.some((group) => group.groupId === 'failed')
    ? ['failed']
    : groups.every((group) => group.groupId === 'not-checked')
      ? ['not-checked']
      : [];

  const items: { value: string; slotTrigger: ReactNode; slotContent: ReactNode }[] = groups.map(
    ({ groupId, rows }) => ({
      value: groupId,
      slotTrigger: (
        <Flex align="center" gap="inherit">
          <GroupIcon groupId={groupId} />
          {countLabel(rows.length, groupId)}
        </Flex>
      ),
      slotContent: (
        <Stack gap="density-sm">
          {rows.map((result) => (
            <CheckRow key={result.check.id} result={result} />
          ))}
        </Stack>
      ),
    })
  );

  return (
    <TitledList>
      <Accordion
        // New results should reopen on their own default, so remount when the groups change.
        key={groups.map((group) => `${group.groupId}:${group.rows.length}`).join('|')}
        multiple
        defaultValue={defaultOpen}
        items={items}
      />
    </TitledList>
  );
};
