// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ControlledSwitch } from '@nemo/common/src/components/form/ControlledSwitch';
import { FormModal } from '@nemo/common/src/components/FormModal';
import { WorkspaceModelSelect } from '@nemo/common/src/components/ModelSelectV2';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { getCompassGetAnalysisConfigQueryKey } from '@nemo/sdk/generated/compass/compass-analysis-configs';
import type { AnalysisConfig } from '@nemo/sdk/generated/compass/schema';
import { FormField, Stack, Text } from '@nvidia/foundations-react-core';
import { isQualifiedModelRef } from '@studio/api/insightsAnalysis';
import { queryClient } from '@studio/api/queryClient';
import {
  type AnalysisConfigDraft,
  saveAnalysisConfig,
} from '@studio/routes/agents/AgentDetailRoute/analysis/saveAnalysisConfig';
import { type FC, useState } from 'react';
import { useForm, useWatch } from 'react-hook-form';

interface InsightsSettingsModalProps {
  workspace: string;
  agent: string;
  config?: AnalysisConfig;
  onClose: () => void;
}

const unqualifiedError = (value: string) =>
  `Stored value "${value}" is not workspace-qualified. Pick a model to replace it.`;

export const InsightsSettingsModal: FC<InsightsSettingsModalProps> = ({
  workspace,
  agent,
  config,
  onClose,
}) => {
  const toast = useToast();
  const [saving, setSaving] = useState(false);
  const { control, handleSubmit, setValue } = useForm<AnalysisConfigDraft>({
    defaultValues: {
      enabled: config?.enabled ?? false,
      defaultModel: config?.default_model ?? '',
      fastModel: config?.fast_model ?? '',
    },
  });
  const [defaultModel, fastModel] = useWatch({ control, name: ['defaultModel', 'fastModel'] });
  const defaultModelInvalid = !!defaultModel && !isQualifiedModelRef(defaultModel);
  const fastModelInvalid = !!fastModel && !isQualifiedModelRef(fastModel);

  const onSubmit = async (draft: AnalysisConfigDraft) => {
    setSaving(true);
    try {
      await saveAnalysisConfig(workspace, agent, draft, config);
      toast.success('Insights settings saved.');
      onClose();
    } catch (saveError) {
      toast.error(
        saveError instanceof Error ? saveError.message : 'Failed to save the insights settings.'
      );
    } finally {
      await queryClient.invalidateQueries({
        queryKey: getCompassGetAnalysisConfigQueryKey(workspace, agent),
      });
      setSaving(false);
    }
  };

  return (
    <FormModal
      open
      title={
        <Stack gap="1">
          <Text kind="title/sm">Insights settings</Text>
          <Text kind="body/regular/sm" className="text-secondary">
            Models and scheduling for <strong>{agent}</strong>&apos;s insights analysis.
          </Text>
        </Stack>
      }
      submitButtonText="Save"
      className="w-[90vw] max-w-[560px]"
      onSubmit={(event) => void handleSubmit(onSubmit)(event)}
      onClose={onClose}
      disabled={saving}
      loading={saving}
      submitDisabled={!defaultModel || !fastModel || defaultModelInvalid || fastModelInvalid}
      attributes={{ SubmitButton: { color: 'brand' } }}
    >
      <Stack gap="density-lg">
        <FormField
          slotLabel="Default model"
          slotHelp="Used for quality-critical analysis work."
          status={defaultModelInvalid ? 'error' : undefined}
          slotError={unqualifiedError(defaultModel)}
        >
          <WorkspaceModelSelect
            workspace={workspace}
            value={defaultModel ? { model: defaultModel } : null}
            onValueChange={({ model }) => setValue('defaultModel', model)}
            placeholder="Select a default model"
            hideAdapters
            fullWidth
            aria-label="Default model"
          />
        </FormField>
        <FormField
          slotLabel="Fast model"
          slotHelp="Used for latency-sensitive analysis work."
          status={fastModelInvalid ? 'error' : undefined}
          slotError={unqualifiedError(fastModel)}
        >
          <WorkspaceModelSelect
            workspace={workspace}
            value={fastModel ? { model: fastModel } : null}
            onValueChange={({ model }) => setValue('fastModel', model)}
            placeholder="Select a fast model"
            hideAdapters
            fullWidth
            aria-label="Fast model"
          />
        </FormField>
        <ControlledSwitch
          useControllerProps={{ control, name: 'enabled' }}
          size="small"
          slotLabel="Run periodic analysis"
          formFieldProps={{
            labelable: false,
            slotHelp: "Analyzes this agent's new traces on the platform's schedule.",
          }}
          attributes={{ Flex: { justify: 'start' } }}
        />
      </Stack>
    </FormModal>
  );
};
