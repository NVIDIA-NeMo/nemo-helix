// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { zodResolver } from '@hookform/resolvers/zod';
import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { toValidEntityName } from '@nemo/common/src/utils/entityName';
import { ChevronLeft } from '@nemo/icons/icons';
import { Button, FormField, Stack, Stepper, Text, TextInput } from '@nvidia/foundations-react-core';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { BudgetSection } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/BudgetSection';
import { EvaluationSection } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/EvaluationSection';
import {
  DEFAULT_PROMPT_OPTIONS,
  optimizationFormSchema,
  type OptimizationFormOutput,
  type OptimizationFormValues,
  promptIssues,
  sweepableVersions,
} from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/formValues';
import { IntentSection } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/IntentSection';
import { buildOptimizationName } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/optimizationName';
import { optimizationTargets } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/optimizationTargets';
import { PromptSection } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/PromptSection';
import { RunSummaryPanel } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/RunSummaryPanel';
import { useStudyRowCount } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/useStudyRowCount';
import {
  budgetById,
  intentById,
} from '@studio/routes/agents/AgentDetailRoute/optimizations/optimizationCatalog';
import type { AgentEvaluationRow } from '@studio/routes/agents/AgentDetailRoute/useAgentDetails';
import { type FC, useEffect, useMemo, useRef, useState } from 'react';
import { FormProvider, useController, useForm } from 'react-hook-form';

const DEFAULT_INTENT = 'accuracy' as const;

export interface NewOptimizationFormProps {
  agentName?: string;
  evals: AgentEvaluationRow[];
  isEvalsPending: boolean;
  /** Returns to the strategy picker; the target of the back button above the header. */
  onBack: () => void;
  /**
   * Starts the study from the validated answers. A rejection is shown beside the run button, so
   * its message should be one a user can act on. Left unset, the run button stays closed.
   */
  onSubmit?: (values: OptimizationFormOutput) => Promise<void>;
}

/**
 * Configure a numeric HPO study for one agent.
 *
 * Renders in place of the studies table rather than in a modal: the form carries a run summary
 * beside it, which does not survive a dialog's width, and its own back button is what returns to
 * the strategy picker it was chosen from.
 *
 * The user answers three questions — what to tune for, what to score against, how many trials —
 * and may opt into a fourth: whether to tune the system prompt, by model or from their own
 * versions. Nothing here asks for a config path or a fileset; those are derived on submit.
 */
export const NewOptimizationForm: FC<NewOptimizationFormProps> = ({
  agentName,
  evals,
  isEvalsPending,
  onBack,
  onSubmit,
}) => {
  const workspace = useWorkspaceFromPath();
  const targets = useMemo(() => optimizationTargets(evals), [evals]);

  const methods = useForm<OptimizationFormValues, unknown, OptimizationFormOutput>({
    resolver: zodResolver(optimizationFormSchema),
    mode: 'onTouched',
    defaultValues: {
      name: agentName ? buildOptimizationName(agentName, DEFAULT_INTENT) : '',
      intent: DEFAULT_INTENT,
      budget: 'standard',
      experimentId: '',
      searchSpace: intentById(DEFAULT_INTENT).parameters,
      prompt: DEFAULT_PROMPT_OPTIONS,
    },
  });

  const {
    control,
    watch,
    setValue,
    handleSubmit,
    formState: { errors, isSubmitted, isSubmitting, touchedFields },
  } = methods;

  const {
    field: { value: nameValue, onChange: onNameChange, onBlur: onNameBlur },
  } = useController({ control, name: 'name' });
  const [isNameGenerated, setIsNameGenerated] = useState(true);
  const generatedFor = useRef(`${agentName ?? ''}:${DEFAULT_INTENT}`);

  const preview = toValidEntityName(nameValue, '');

  const intentId = watch('intent');
  const intent = intentById(intentId);
  const budget = budgetById(watch('budget'));
  const searchSpace = watch('searchSpace');
  const experimentId = watch('experimentId');
  const prompt = watch('prompt');

  // Regenerate when the intent changes, since the intent is part of the name — and when the agent
  // finally resolves, which is what leaves the initial name empty.
  useEffect(() => {
    if (!isNameGenerated || !agentName) {
      return;
    }
    const key = `${agentName}:${intentId}`;
    if (generatedFor.current === key) {
      return;
    }
    generatedFor.current = key;
    setValue('name', buildOptimizationName(agentName, intentId), { shouldValidate: true });
  }, [agentName, intentId, isNameGenerated, setValue]);

  // The most recent evaluation is the one a user almost always means, so seed it — but only once
  // the list has actually arrived, which is after the form's defaults are set.
  useEffect(() => {
    if (!experimentId && targets[0]) {
      setValue('experimentId', targets[0].experimentId, { shouldValidate: true });
    }
  }, [experimentId, targets, setValue]);

  const target = targets.find((candidate) => candidate.experimentId === experimentId);
  const { rowCount, error: rowsError } = useStudyRowCount(workspace, target);

  const nameError = touchedFields.name || isSubmitted ? errors.name?.message : undefined;

  // First failing check wins, in the order the user meets them on the page.
  const blockingChecks: [boolean, string][] = [
    [!agentName, 'No agent selected.'],
    [!experimentId, 'Pick an evaluation to score trials against.'],
    [!!nameError, 'Fix the name before running.'],
    [!!errors.searchSpace, 'Fix the search space before running.'],
    ...promptIssues(prompt).map(({ message }): [boolean, string] => [true, message]),
    [!onSubmit, 'Running a study from here is not available yet.'],
  ];
  const blockingReason = blockingChecks.find(([blocked]) => blocked)?.[1];

  // The prompt step only becomes the one in progress once the user opts into it.
  let activeStep = 1;
  if (experimentId) {
    activeStep = prompt.enabled ? 4 : 3;
  }

  const [submitError, setSubmitError] = useState<string | undefined>();

  const submit = handleSubmit(async (values) => {
    if (!onSubmit) {
      return;
    }
    setSubmitError(undefined);
    try {
      await onSubmit(values);
    } catch (error) {
      setSubmitError(getErrorMessage(error as Error, 'Could not start the optimization.'));
    }
  });

  return (
    <FormProvider {...methods}>
      <Stack gap="density-xl" className="w-full">
        <Button kind="tertiary" className="w-fit px-0" onClick={onBack}>
          <ChevronLeft className="size-4" aria-hidden />
          Back
        </Button>

        <Stack gap="density-sm">
          <Text kind="title/sm">New optimization</Text>
          <Text kind="body/regular/sm" color="secondary">
            Parameter sweep{agentName ? ` on ${agentName}` : ''}. Choose what to tune for, what to
            score it against, and how hard to look.
          </Text>
        </Stack>

        <div className="grid grid-cols-1 items-start gap-8 xl:grid-cols-[minmax(0,1fr)_380px]">
          <Stack gap="density-2xl">
            <FormField
              slotLabel="Name"
              slotError={nameError}
              slotHelp={
                nameError
                  ? undefined
                  : isNameGenerated
                    ? 'Named for you from the agent and what you are tuning for. Edit it if you want something else.'
                    : preview && (
                        <>
                          Your optimization will be created as{' '}
                          <span className="text-primary">{preview}</span>
                        </>
                      )
              }
              status={nameError ? 'error' : undefined}
            >
              <TextInput
                value={nameValue}
                disabled={isSubmitting}
                status={nameError ? 'error' : undefined}
                onChange={(event) => {
                  setIsNameGenerated(false);
                  onNameChange(event.currentTarget.value);
                }}
                onBlur={onNameBlur}
              />
            </FormField>

            <Stepper
              layout="vertical"
              aria-label="Optimization setup"
              activeStep={activeStep}
              items={[
                {
                  slotHeading: 'What are you tuning for?',
                  slotDescription: 'Pick one — it sets the parameters we sweep',
                  slotSuccessIndicator: 1,
                  slotContent: <IntentSection />,
                },
                {
                  slotHeading: 'Test it against',
                  slotDescription: 'Its latest evaluation supplies the dataset and metrics',
                  slotSuccessIndicator: 2,
                  slotContent: (
                    <EvaluationSection
                      targets={targets}
                      selected={target}
                      isLoading={isEvalsPending}
                    />
                  ),
                },
                {
                  slotHeading: 'How hard should we look?',
                  slotDescription: 'More trials, better odds of a win',
                  slotSuccessIndicator: 3,
                  slotContent: <BudgetSection />,
                },
                {
                  slotHeading: 'Tune the prompt too?',
                  slotDescription: 'Optional — let a model rewrite it, or try your own versions',
                  slotSuccessIndicator: 4,
                  slotContent: <PromptSection workspace={workspace} agentName={agentName} />,
                },
              ]}
            />
          </Stack>

          <RunSummaryPanel
            intent={intent}
            budget={budget}
            searchSpace={searchSpace}
            promptMode={prompt.enabled ? prompt.mode : undefined}
            promptVersions={sweepableVersions(prompt.versions).length}
            rows={rowCount}
            blockingReason={blockingReason}
            submitError={
              rowsError && submitError && rowsError !== submitError
                ? `${rowsError} ${submitError}`
                : (rowsError ?? submitError)
            }
            isSubmitting={isSubmitting}
            onRun={() => void submit()}
          />
        </div>
      </Stack>
    </FormProvider>
  );
};
