// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Add } from '@nemo/icons/icons';
import { useListExperiments } from '@nemo/sdk/generated/platform/experiments';
import {
  Flex,
  FormField,
  SelectContent,
  SelectItem,
  SelectListbox,
  SelectRoot,
  SelectTrigger,
} from '@nvidia/foundations-react-core';
import type { EvaluationFormValues } from '@studio/components/evaluation/EvalWizard/types';
import { orderExperimentsForModels } from '@studio/components/evaluation/ModelEvaluationWizard/experimentOrdering';
import { ExperimentCreateModal } from '@studio/components/ExperimentCreateModal';
import { ExperimentTypeBadge } from '@studio/components/ExperimentTypeBadge';
import { DEFAULT_LARGE_PAGE_SIZE } from '@studio/constants/constants';
import { type FC, useMemo, useState } from 'react';
import { useController, useFormContext } from 'react-hook-form';

/** Select values for the two entries that are not an experiment. Reserved: an experiment's name is
 *  a valid entity name, which can never be either literal. */
const NO_EXPERIMENT = '__none__';
const CREATE_NEW = '__create_new__';

/**
 * Optionally adds this run to an experiment, so its scores land on that experiment's leaderboard next
 * to its other runs. Left empty, the run behaves as it always has and publishes nowhere.
 *
 * Experiments of agents are listed after the rest rather than hidden: an experiment's type is a hint,
 * and nothing stops a model run from joining one.
 */
export const ExperimentSelectField: FC<{ workspace: string }> = ({ workspace }) => {
  const { control, setValue } = useFormContext<EvaluationFormValues>();
  const { field } = useController({ control, name: 'experiment' });
  const [creating, setCreating] = useState(false);

  const { data, isLoading } = useListExperiments(workspace, { page_size: DEFAULT_LARGE_PAGE_SIZE });
  const experiments = useMemo(() => orderExperimentsForModels(data?.data ?? []), [data]);

  return (
    <>
      <FormField
        slotLabel="Experiment (Optional)"
        slotHelp="Publish this run's results to an experiment so you can compare it with other runs. Leave empty to keep the results with this run only."
      >
        <SelectRoot
          value={field.value || NO_EXPERIMENT}
          onValueChange={(value: string) => {
            if (value === CREATE_NEW) {
              setCreating(true);
              return;
            }
            field.onChange(value === NO_EXPERIMENT ? '' : value);
          }}
          disabled={isLoading}
        >
          <SelectTrigger
            className="w-full"
            placeholder={isLoading ? 'Loading experiments…' : 'No experiment'}
            aria-label="Experiment"
            renderValue={(value) => (value === NO_EXPERIMENT ? 'No experiment' : String(value))}
          />
          <SelectContent className="w-(--radix-popper-anchor-width)">
            <SelectListbox>
              <SelectItem value={NO_EXPERIMENT}>No experiment</SelectItem>
              {experiments.map((experiment) => (
                <SelectItem key={experiment.id} value={experiment.name}>
                  <Flex gap="density-sm" align="center">
                    {experiment.name}
                    <ExperimentTypeBadge type={experiment.type} />
                  </Flex>
                </SelectItem>
              ))}
              {/* Last in the list, matching the other "create new" pickers. */}
              <SelectItem value={CREATE_NEW}>
                <Flex gap="density-sm" align="center">
                  <Add className="size-4" />
                  Create new experiment
                </Flex>
              </SelectItem>
            </SelectListbox>
          </SelectContent>
        </SelectRoot>
      </FormField>
      <ExperimentCreateModal
        open={creating}
        onClose={() => setCreating(false)}
        workspace={workspace}
        defaultType="model"
        onCreated={(experiment) => setValue('experiment', experiment.name, { shouldDirty: true })}
      />
    </>
  );
};
