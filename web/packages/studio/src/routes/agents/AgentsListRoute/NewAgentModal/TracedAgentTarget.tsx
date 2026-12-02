// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FormField, RadioGroup, Stack, Text, TextInput } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

export const ImportTarget = {
  Existing: 'existing',
  New: 'new',
} as const;

export type ImportTarget = (typeof ImportTarget)[keyof typeof ImportTarget];

interface TracedAgentTargetProps {
  existingAgents: readonly string[];
  newAgents: readonly string[];
  invalidAgents: readonly string[];
  includesUnattributable: boolean;
  target: ImportTarget;
  onTargetChange: (target: ImportTarget) => void;
  newName: string;
  canonicalName?: string;
  onNewNameChange: (name: string) => void;
  newNameError?: string;
  disabled?: boolean;
}

const quoteList = (names: readonly string[]) => {
  const quoted = names.map((name) => `"${name}"`);
  if (quoted.length <= 1) {
    return quoted.join('');
  }
  return `${quoted.slice(0, -1).join(', ')} and ${quoted[quoted.length - 1]}`;
};

const joinSentences = (...sentences: (string | undefined)[]) =>
  sentences.filter(Boolean).join(' ') || undefined;

const NewNameField: FC<
  Pick<TracedAgentTargetProps, 'newName' | 'onNewNameChange' | 'newNameError' | 'disabled'> & {
    label: string;
    help?: string;
  }
> = ({ label, help, newName, onNewNameChange, newNameError, disabled }) => (
  <FormField
    slotLabel={label}
    slotHelp={help}
    status={newNameError ? 'error' : undefined}
    slotError={newNameError}
  >
    <TextInput value={newName} onValueChange={onNewNameChange} disabled={disabled} />
  </FormField>
);

export const TracedAgentTarget: FC<TracedAgentTargetProps> = ({
  existingAgents,
  newAgents,
  invalidAgents,
  includesUnattributable,
  target,
  onTargetChange,
  newName,
  canonicalName,
  onNewNameChange,
  newNameError,
  disabled,
}) => {
  const registeredAs =
    canonicalName && canonicalName !== newName.trim()
      ? `Registered as "${canonicalName}".`
      : undefined;
  const unattributableNote = includesUnattributable
    ? 'Chat completions and OTLP protobufs keep the agent named in their own spans.'
    : undefined;

  if (existingAgents.length > 0) {
    const one = existingAgents.length === 1;
    const label = `${quoteList(existingAgents)} ${one ? 'is' : 'are'} already registered`;
    return (
      <Stack gap="density-md" data-testid="existing-agent-choice">
        <FormField
          slotLabel={label}
          labelable={false}
          slotHelp={
            target === ImportTarget.Existing
              ? joinSentences(
                  newAgents.length > 0
                    ? `${quoteList(newAgents)} will be registered as new.`
                    : undefined,
                  invalidAgents.length > 0
                    ? `${quoteList(invalidAgents)} ${invalidAgents.length === 1 ? "isn't a valid agent name" : "aren't valid agent names"}; register as a new agent to name these records.`
                    : undefined
                )
              : undefined
          }
        >
          <RadioGroup
            name="import-target"
            aria-label={label}
            value={target}
            onValueChange={(value) => onTargetChange(value as ImportTarget)}
            disabled={disabled}
            items={[
              {
                value: ImportTarget.Existing,
                children: one
                  ? `Add to ${quoteList(existingAgents)}`
                  : 'Add to the existing agents',
              },
              { value: ImportTarget.New, children: 'Register as a new agent' },
            ]}
          />
        </FormField>
        {target === ImportTarget.New ? (
          <NewNameField
            label="New agent name"
            help={joinSentences(registeredAs, unattributableNote)}
            newName={newName}
            onNewNameChange={onNewNameChange}
            newNameError={newNameError}
            disabled={disabled}
          />
        ) : null}
      </Stack>
    );
  }

  if (newAgents.length === 0 || invalidAgents.length > 0) {
    const reason =
      invalidAgents.length > 0
        ? `${quoteList(invalidAgents)} ${invalidAgents.length === 1 ? "isn't a valid agent name" : "aren't valid agent names"}, so the records are registered under this name.`
        : "These files don't name an agent, so their records are registered under this name.";
    return (
      <NewNameField
        label="Agent name"
        help={joinSentences(registeredAs ?? reason, unattributableNote)}
        newName={newName}
        onNewNameChange={onNewNameChange}
        newNameError={newNameError}
        disabled={disabled}
      />
    );
  }

  return (
    <FormField
      slotLabel={newAgents.length === 1 ? 'Agent' : 'Agents'}
      labelable={false}
      slotHelp={joinSentences('Named in these files and registered as new.', unattributableNote)}
      data-testid="traced-agents-to-register"
    >
      <Text kind="body/regular/sm">{newAgents.join(', ')}</Text>
    </FormField>
  );
};
