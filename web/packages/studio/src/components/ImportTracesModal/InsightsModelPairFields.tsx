// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { WorkspaceModelSelect } from '@nemo/common/src/components/ModelSelectV2';
import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import { Button, Flex, FormField, Stack, Text } from '@nvidia/foundations-react-core';
import { isQualifiedModelRef } from '@studio/api/insightsAnalysis';
import { InsightsModelWarning } from '@studio/components/ImportTracesModal/InsightsModelWarning';
import { isLightningModel } from '@studio/components/ImportTracesModal/modelGuidance';
import type { FC } from 'react';

export interface InsightsModelPairFieldsProps {
  /** Workspace whose model catalogue the dropdowns search. */
  workspace: string;
  /** The agent whose stored config prefilled the pair, when exactly one is known. */
  agent?: string;
  /** True once the stored config lookup settled without producing a config. */
  unresolved: boolean;
  /** True when the agent has no stored config yet, so the picked pair is saved as its config. */
  firstRun?: boolean;
  defaultModel: string;
  fastModel: string;
  onDefaultModelChange: (value: string) => void;
  onFastModelChange: (value: string) => void;
  /** The stored pair a blank picker falls back to; makes each picker clearable. */
  stored?: { defaultModel?: string; fastModel?: string };
}

/**
 * A stored ref is shown even when it names another workspace, so it stays visible rather than
 * reading as an empty dropdown. The dropdown itself only searches {@link workspace}.
 */
const errorFor = (value: string): string | undefined =>
  value.length > 0 && !isQualifiedModelRef(value)
    ? `Stored value "${value}" is not a workspace-qualified Model Entity ID. Pick a model to replace it.`
    : undefined;

const defaultLabel = (ref?: string) =>
  ref ? `Default (${getPartsFromReference(ref).name || ref})` : 'Default';

interface ModelFieldProps {
  workspace: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  storedRef?: string | null;
}

const fieldError = (label: string, value: string, storedRef?: string | null) => {
  if (value || storedRef === undefined) {
    return errorFor(value);
  }
  return storedRef
    ? errorFor(storedRef)
    : `The analysis config has no stored ${label.toLowerCase()}. Pick one for this run.`;
};

const ModelField: FC<ModelFieldProps> = ({ workspace, label, value, onChange, storedRef }) => {
  const clearable = storedRef !== undefined;
  const error = fieldError(label, value, storedRef);
  return (
    <FormField slotLabel={label} slotError={error} status={error ? 'error' : undefined}>
      <Flex gap="density-sm" align="center">
        <WorkspaceModelSelect
          workspace={workspace}
          value={value ? { model: value } : null}
          onValueChange={({ model }) => onChange(model)}
          placeholder={
            clearable ? defaultLabel(storedRef ?? undefined) : `Select a ${label.toLowerCase()}`
          }
          hideAdapters
          fullWidth
          aria-label={label}
        />
        {clearable && value ? (
          <Button kind="tertiary" size="small" onClick={() => onChange('')}>
            Use default
          </Button>
        ) : null}
      </Flex>
      {isLightningModel(value || storedRef || '') ? <InsightsModelWarning /> : null}
    </FormField>
  );
};

interface PairHelpOptions {
  agent?: string;
  unresolved: boolean;
  firstRun: boolean;
  hasStored: boolean;
}

const pairHelp = ({ agent, unresolved, firstRun, hasStored }: PairHelpOptions): string => {
  if (unresolved) {
    return 'The stored model pair could not be read, so both models are required for this run.';
  }
  if (firstRun) {
    return `Pick the models Compass uses for "${agent}". They're saved to the agent's insights settings.`;
  }
  if (hasStored) {
    return `Leave a model on Default to use the stored analysis config for "${agent}". A choice here applies to this run only.`;
  }
  if (agent) {
    return `Prefilled from the stored analysis config for "${agent}". Changing either one applies to this run only.`;
  }
  return 'Applied to every agent in this import, replacing each stored analysis config pair. Leave unset to keep each stored value.';
};

/**
 * Shows the default/fast pair the analysis run will use and lets either half be replaced for this
 * run without editing the stored config. Without `stored`, the pickers are prefilled by the caller.
 */
export const InsightsModelPairFields: FC<InsightsModelPairFieldsProps> = ({
  workspace,
  agent,
  unresolved,
  firstRun = false,
  defaultModel,
  fastModel,
  onDefaultModelChange,
  onFastModelChange,
  stored,
}) => (
  <Stack gap="density-md">
    <Text className="text-secondary" kind="body/regular/xs">
      {pairHelp({ agent, unresolved, firstRun, hasStored: !!stored })}
    </Text>

    <ModelField
      workspace={workspace}
      label="Default model"
      value={defaultModel}
      onChange={onDefaultModelChange}
      storedRef={stored ? (stored.defaultModel ?? null) : undefined}
    />
    <ModelField
      workspace={workspace}
      label="Fast model"
      value={fastModel}
      onChange={onFastModelChange}
      storedRef={stored ? (stored.fastModel ?? null) : undefined}
    />
  </Stack>
);
