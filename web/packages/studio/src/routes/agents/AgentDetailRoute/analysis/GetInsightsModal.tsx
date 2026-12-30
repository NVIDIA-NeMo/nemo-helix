// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { getCompassGetAnalysisConfigQueryKey } from '@nemo/sdk/generated/compass/compass-analysis-configs';
import type { AnalysisConfig } from '@nemo/sdk/generated/compass/schema';
import { queryClient } from '@studio/api/queryClient';
import {
  type TriggerInsightsRunVariables,
  useTriggerInsightsRun,
} from '@studio/api/useTriggerInsightsRun';
import { RunAnalysisModal } from '@studio/routes/agents/AgentDetailRoute/analysis/RunAnalysisModal';
import { saveAnalysisConfig } from '@studio/routes/agents/AgentDetailRoute/analysis/saveAnalysisConfig';
import { type FC, useState } from 'react';

interface GetInsightsModalProps {
  workspace: string;
  agent: string;
  config?: AnalysisConfig;
  onClose: () => void;
  onStarted: () => void;
}

export const GetInsightsModal: FC<GetInsightsModalProps> = ({
  workspace,
  agent,
  config,
  onClose,
  onStarted,
}) => {
  const toast = useToast();
  const [saving, setSaving] = useState(false);
  const [setupPending, setSetupPending] = useState(!config);
  const [savedConfig, setSavedConfig] = useState<AnalysisConfig>();
  const currentConfig = config ?? savedConfig;
  const triggerRun = useTriggerInsightsRun(workspace);

  const saveFirstRunModels = async ({ overrides }: TriggerInsightsRunVariables) => {
    setSaving(true);
    try {
      return await saveAnalysisConfig(
        workspace,
        agent,
        {
          enabled: false,
          defaultModel: overrides?.default_model ?? '',
          fastModel: overrides?.fast_model ?? '',
        },
        config
      );
    } catch (saveError) {
      toast.error(
        saveError instanceof Error ? saveError.message : 'Failed to save the analysis models.'
      );
      return undefined;
    } finally {
      await queryClient.invalidateQueries({
        queryKey: getCompassGetAnalysisConfigQueryKey(workspace, agent),
      });
      setSaving(false);
    }
  };

  const handleRun = async (variables: TriggerInsightsRunVariables) => {
    const storedConfig = setupPending ? await saveFirstRunModels(variables) : currentConfig;
    if (!storedConfig) {
      return;
    }
    setSavedConfig(storedConfig);
    setSetupPending(false);
    const runVariables = { ...variables, options: { ...variables.options, storedConfig } };
    triggerRun.mutate(runVariables, {
      onSuccess: ({ status, jobName, message }) => {
        if (status === 'started') {
          toast.success(`Queued analysis run "${jobName}".`);
          onStarted();
        } else {
          toast.error(message ?? 'Failed to start the analysis run.');
        }
      },
      onError: (runError) => toast.error(runError.message),
    });
  };

  return (
    <RunAnalysisModal
      workspace={workspace}
      agent={agent}
      config={setupPending ? undefined : currentConfig}
      running={saving || triggerRun.isPending}
      onClose={onClose}
      onRun={(variables) => void handleRun(variables)}
    />
  );
};
