// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { zodResolver } from '@hookform/resolvers/zod';
import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { ControlledCheckbox } from '@nemo/common/src/components/form/ControlledCheckbox';
import { ControlledRadioGroup } from '@nemo/common/src/components/form/ControlledRadioGroup';
import { FormModal } from '@nemo/common/src/components/FormModal';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import {
  getAnonymizerListEvaluateJobsQueryKey,
  useAnonymizerCreateEvaluateJob,
} from '@nemo/sdk/generated/anonymizer/anonymizer';
import type { RunJob } from '@nemo/sdk/generated/anonymizer/schema';
import { Stack, Text } from '@nvidia/foundations-react-core';
import {
  buildEvaluateRequest,
  DEFAULT_RUN_EVALUATION_FORM,
  JUDGE_SOURCE_CUSTOM,
  JUDGE_SOURCE_RUN,
  runEvaluationFormSchema,
  runJudgeModels,
  type RunEvaluationFormData,
} from '@studio/components/RunAnonymizerEvaluationModal/schema';
import { RoleModelSelect } from '@studio/routes/AnonymizerBuilderRoute/components/RoleModelSelect';
import { JUDGE_ROLE } from '@studio/routes/AnonymizerBuilderRoute/constants';
import { useAnonymizerModels } from '@studio/routes/AnonymizerBuilderRoute/useAnonymizerModels';
import { getAnonymizerEvaluateJobRoute } from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { useEffect, useMemo, useRef, type FC } from 'react';
import { FormProvider, useForm, useWatch } from 'react-hook-form';
import { useNavigate } from 'react-router';

const JudgeModelSelect: FC = () => {
  const { models, isLoading, applyModel } = useAnonymizerModels();
  const servedModelIds = useMemo(() => new Set(models.map((model) => model.id)), [models]);

  return (
    <RoleModelSelect
      role={JUDGE_ROLE}
      servedModelIds={servedModelIds}
      providersLoading={isLoading}
      applyModel={applyModel}
    />
  );
};

interface RunAnonymizerEvaluationModalProps {
  readonly workspace: string;
  readonly runJob: RunJob;
  readonly onClose: () => void;
}

export const RunAnonymizerEvaluationModal: FC<RunAnonymizerEvaluationModalProps> = ({
  workspace,
  runJob,
  onClose,
}) => {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const toast = useToast();
  const methods = useForm<RunEvaluationFormData>({
    resolver: zodResolver(runEvaluationFormSchema),
    defaultValues: DEFAULT_RUN_EVALUATION_FORM,
  });
  const { control, handleSubmit } = methods;
  const judgeSource = useWatch({ control, name: 'judgeSource' });
  const runModels = runJudgeModels(runJob);
  const closedRef = useRef(false);

  useEffect(() => {
    closedRef.current = false;
    return () => {
      closedRef.current = true;
    };
  }, []);

  const { mutateAsync: createEvaluateJob, isPending } = useAnonymizerCreateEvaluateJob({
    mutation: {
      onSuccess: () =>
        queryClient.invalidateQueries({
          queryKey: getAnonymizerListEvaluateJobsQueryKey(workspace),
        }),
    },
  });

  const runEvaluation = async (form: RunEvaluationFormData) => {
    try {
      const evaluateJob = await createEvaluateJob({
        workspace,
        data: { spec: buildEvaluateRequest(runJob, form) },
      });
      toast.success('Evaluation started.');
      if (closedRef.current) {
        return;
      }
      navigate(getAnonymizerEvaluateJobRoute(workspace, evaluateJob.name));
      onClose();
    } catch (error) {
      const fallback = 'Failed to start the evaluation.';
      toast.error(error instanceof Error ? getErrorMessage(error, fallback) : fallback);
    }
  };

  return (
    <FormModal
      open
      onClose={onClose}
      title={`Run evaluation on '${runJob.name}'?`}
      submitButtonText="Run Evaluation"
      loading={isPending}
      disabled={isPending}
      cancelableWhileDisabled
      onSubmit={handleSubmit(runEvaluation)}
    >
      <FormProvider {...methods}>
        <Stack gap="density-lg" className="mb-4">
          <Text className="leading-relaxed">This re-judges the run&apos;s output.</Text>
          <ControlledRadioGroup
            items={[
              {
                value: JUDGE_SOURCE_RUN,
                children: runModels.length
                  ? `Same as the run (${runModels.join(', ')})`
                  : 'Same as the run',
              },
              { value: JUDGE_SOURCE_CUSTOM, children: 'Choose a model' },
            ]}
            useControllerProps={{ name: 'judgeSource', control }}
            formFieldProps={{ slotLabel: 'Judge model', labelable: false }}
          />
          {judgeSource === JUDGE_SOURCE_CUSTOM ? <JudgeModelSelect /> : null}
          <ControlledCheckbox
            slotLabel="Also score detection validity"
            useControllerProps={{ name: 'computeDetectionValidity', control }}
          />
        </Stack>
      </FormProvider>
    </FormModal>
  );
};
