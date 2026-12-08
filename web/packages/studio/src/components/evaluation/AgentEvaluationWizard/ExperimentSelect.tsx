// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ControlledSearchableSelect } from '@nemo/common/src/components/form/ControlledSearchableSelect';
import { useListExperiments } from '@nemo/sdk/generated/platform/experiments';
import type { ExperimentResponse } from '@nemo/sdk/generated/platform/schema';
import { MenuItem } from '@nvidia/foundations-react-core';
import {
  defaultExperimentName,
  isDefaultExperiment,
} from '@studio/components/evaluation/defaultExperiment';
import { ExperimentCreateModal } from '@studio/components/ExperimentCreateModal';
import { DEFAULT_LARGE_PAGE_SIZE } from '@studio/constants/constants';
import { useState } from 'react';
import { createPortal } from 'react-dom';
import { type FieldPath, type FieldValues, type PathValue, useFormContext } from 'react-hook-form';

export const NO_EXPERIMENT = '__none__';

interface ExperimentSelectProps<T extends FieldValues> {
  name: FieldPath<T>;
  workspace: string;
  agent: string;
  disabled?: boolean;
}

export const ExperimentSelect = <T extends FieldValues>({
  name,
  workspace,
  agent,
  disabled,
}: ExperimentSelectProps<T>) => {
  const { setValue } = useFormContext<T>();
  const [isCreating, setIsCreating] = useState(false);
  const [created, setCreated] = useState<ExperimentResponse[]>([]);
  const { data, isLoading } = useListExperiments(workspace, {
    page_size: DEFAULT_LARGE_PAGE_SIZE,
    sort: '-created_at',
  });
  const listed = data?.data ?? [];
  const experiments = [
    ...created.filter((experiment) => !listed.some(({ id }) => id === experiment.id)),
    ...listed,
  ].filter((experiment) => !isDefaultExperiment(experiment));
  const noneLabel = `None (added to ${defaultExperimentName(agent)})`;

  return (
    <>
      <ControlledSearchableSelect
        useControllerProps={{ name }}
        options={[
          { value: NO_EXPERIMENT, label: noneLabel },
          ...experiments.map((experiment) => ({ value: experiment.id, label: experiment.name })),
        ]}
        isLoading={isLoading}
        disabled={disabled}
        triggerPlaceholder={noneLabel}
        searchPlaceholder="Search experiments..."
        emptyMessage="No experiment matches that search"
        listFooter={({ close }) => (
          <MenuItem
            onClick={() => {
              close();
              setIsCreating(true);
            }}
          >
            New Experiment
          </MenuItem>
        )}
        formFieldProps={{
          slotLabel: 'Experiment (Optional)',
          slotHelp:
            'Groups this run with others for comparison. You can add it to an experiment later from its leaderboard.',
        }}
      />
      {createPortal(
        <ExperimentCreateModal
          open={isCreating}
          onClose={() => setIsCreating(false)}
          workspace={workspace}
          collapseAdvanced
          defaultType="agent"
          onCreated={(experiment) => {
            setCreated((previous) => [experiment, ...previous]);
            setValue(name, experiment.id as PathValue<T, FieldPath<T>>);
          }}
        />,
        document.body
      )}
    </>
  );
};
