// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ControlledSelect } from '@nemo/common/src/components/form/ControlledSelect';
import { FormModal } from '@nemo/common/src/components/FormModal';
import { useCompassGetStatusesAnalysisRunStatus } from '@nemo/sdk/generated/compass/compass-analysis-run-statuses';
import type { AnalysisConfig } from '@nemo/sdk/generated/compass/schema';
import { useListEvaluations } from '@nemo/sdk/generated/platform/evaluations';
import { DatePicker, FormField, Stack, Text } from '@nvidia/foundations-react-core';
import { isQualifiedModelRef } from '@studio/api/insightsAnalysis';
import type { TriggerInsightsRunVariables } from '@studio/api/useTriggerInsightsRun';
import { InsightsModelPairFields } from '@studio/components/ImportTracesModal/InsightsModelPairFields';
import { DEFAULT_LARGE_PAGE_SIZE } from '@studio/constants/constants';
import {
  type SincePreset,
  sinceFor,
} from '@studio/routes/agents/AgentDetailRoute/analysis/analysisSince';
import { formatDateTime } from '@studio/util/date';
import type { FC } from 'react';
import { Controller, useForm, useWatch } from 'react-hook-form';

const ALL_TRACES = '__all__';

interface RunAnalysisFormFields {
  preset: SincePreset;
  custom?: Date;
  evaluation: string;
  defaultModel: string;
  fastModel: string;
}

interface SinceHelpInputs {
  since?: string;
  invalidCustom: boolean;
  missingCursor: boolean;
}

const sinceHelp = ({ since, invalidCustom, missingCursor }: SinceHelpInputs) => {
  if (invalidCustom) {
    return 'Pick a date on or before today.';
  }
  if (missingCursor) {
    return 'The last periodic analysis time could not be read. Pick another range.';
  }
  if (since) {
    return `Analyzes traces that started since ${formatDateTime(since)}.`;
  }
  return "Analyzes the agent's full trace history.";
};

interface RunAnalysisModalProps {
  workspace: string;
  agent: string;
  /** Absent before the agent's first run; the picked models are then required and saved. */
  config?: AnalysisConfig;
  running: boolean;
  onClose: () => void;
  onRun: (variables: TriggerInsightsRunVariables) => void;
}

export const RunAnalysisModal: FC<RunAnalysisModalProps> = ({
  workspace,
  agent,
  config,
  running,
  onClose,
  onRun,
}) => {
  const {
    data: runStatus,
    isFetchedAfterMount,
    isError,
  } = useCompassGetStatusesAnalysisRunStatus(workspace, agent, {
    query: { retry: false, staleTime: 0 },
  });
  const periodicCursor =
    isFetchedAfterMount && !isError ? (runStatus?.last_successful_run_at ?? undefined) : undefined;

  const { control, handleSubmit, setValue } = useForm<RunAnalysisFormFields>({
    defaultValues: {
      preset: 'two-weeks',
      evaluation: ALL_TRACES,
      defaultModel: '',
      fastModel: '',
    },
  });
  const [preset, custom, defaultModel, fastModel] = useWatch({
    control,
    name: ['preset', 'custom', 'defaultModel', 'fastModel'],
  });
  const runDefaultModel = defaultModel || config?.default_model || '';
  const runFastModel = fastModel || config?.fast_model || '';

  // Intake fills an evaluation's agent_names up to a minute after ingest, so reread on every open.
  const { data: evaluations } = useListEvaluations(
    workspace,
    { page_size: DEFAULT_LARGE_PAGE_SIZE, sort: '-created_at', filter: { agent_name: agent } },
    { query: { staleTime: 0 } }
  );
  const evaluationNames = (evaluations?.data ?? []).map(({ name }) => name);

  const since = sinceFor(preset, { now: new Date(), periodicCursor, custom });
  const invalidCustom = preset === 'custom' && !since;
  const missingCursor = preset === 'periodic-cursor' && !periodicCursor;
  const invalidModels = [runDefaultModel, runFastModel].some((ref) => !isQualifiedModelRef(ref));

  const presetItems = [
    { value: 'all', children: 'All history' },
    ...(periodicCursor
      ? [
          {
            value: 'periodic-cursor',
            children: `Since the last periodic analysis (${formatDateTime(periodicCursor)})`,
          },
        ]
      : []),
    { value: 'day', children: 'Last 24 hours' },
    { value: 'week', children: 'Last 7 days' },
    { value: 'two-weeks', children: 'Last 2 weeks' },
    { value: 'month', children: 'Last month' },
    { value: 'custom', children: 'Custom' },
  ];

  const onSubmit = ({ evaluation }: RunAnalysisFormFields) =>
    onRun({
      agent,
      overrides: { default_model: runDefaultModel, fast_model: runFastModel },
      options: {
        since,
        evaluation_id: evaluation === ALL_TRACES ? undefined : evaluation,
        storedConfig: config,
      },
    });

  return (
    <FormModal
      open
      title={
        <Stack gap="1">
          <Text kind="title/sm">Get Insights</Text>
          <Text kind="body/regular/sm" className="text-secondary">
            Analyze <strong>{agent}</strong>&apos;s traces to find recurring failure patterns.
          </Text>
        </Stack>
      }
      submitButtonText="Get Insights"
      className="w-[90vw] max-w-[640px]"
      onSubmit={(event) => void handleSubmit(onSubmit)(event)}
      onClose={onClose}
      disabled={running}
      loading={running}
      submitDisabled={invalidCustom || missingCursor || invalidModels}
      attributes={{ SubmitButton: { color: 'brand' } }}
    >
      <Stack gap="density-lg">
        <ControlledSelect
          useControllerProps={{ control, name: 'preset' }}
          aria-label="Traces to analyze"
          items={presetItems}
          formFieldProps={{
            slotLabel: 'Traces to analyze',
            slotHelp: sinceHelp({ since, invalidCustom, missingCursor }),
          }}
        />

        {preset === 'custom' ? (
          <Controller
            control={control}
            name="custom"
            render={({ field }) => (
              <FormField slotLabel="Analyze traces since">
                <DatePicker
                  defaultValue={field.value}
                  onValueChange={field.onChange}
                  placeholder="yyyy-mm-dd"
                  format="yyyy-MM-dd"
                  disabledMatcher={{ after: new Date() }}
                  endMonth={new Date()}
                />
              </FormField>
            )}
          />
        ) : null}

        <ControlledSelect
          useControllerProps={{ control, name: 'evaluation' }}
          aria-label="Scope to an evaluation"
          disabled={evaluationNames.length === 0}
          items={[
            { value: ALL_TRACES, children: 'All traces' },
            ...evaluationNames.map((name) => ({ value: name, children: name })),
          ]}
          formFieldProps={{
            slotLabel: 'Scope to an evaluation',
            slotHelp:
              evaluationNames.length > 0
                ? 'Reads only the spans recorded for that evaluation, within the time range above.'
                : 'No evaluations have recorded traces for this agent.',
          }}
        />

        <InsightsModelPairFields
          workspace={workspace}
          agent={agent}
          unresolved={false}
          firstRun={!config}
          defaultModel={defaultModel}
          fastModel={fastModel}
          onDefaultModelChange={(value) => setValue('defaultModel', value)}
          onFastModelChange={(value) => setValue('fastModel', value)}
          stored={
            config
              ? { defaultModel: config.default_model, fastModel: config.fast_model }
              : undefined
          }
        />
      </Stack>
    </FormModal>
  );
};
