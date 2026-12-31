// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FormModal, type FormModalProps } from '@nemo/common/src/components/FormModal';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { useListEvaluations } from '@nemo/sdk/generated/platform/evaluations';
import {
  getGetExperimentQueryKey,
  getListExperimentsQueryKey,
  useUpdateExperiment,
  type UpdateExperimentMutationError,
} from '@nemo/sdk/generated/platform/experiments';
import type {
  ExperimentResponse,
  ExperimentResponsesPage,
  ExperimentUpdateRequest,
  ListExperimentsParams,
} from '@nemo/sdk/generated/platform/schema';
import { FormField, Stack, TextInput } from '@nvidia/foundations-react-core';
import { trendVisibilityStorageKey } from '@studio/components/charts/ExperimentTrendChart/visibility';
import {
  EXPERIMENT_SETTINGS_NAMES,
  type ExperimentSettingsValues,
  experimentSettingsFrom,
  experimentSettingsMutationKey,
  experimentSettingsPayload,
} from '@studio/components/evaluation/experimentSettings';
import { ExperimentSettingsFields } from '@studio/components/evaluation/ExperimentSettingsFields';
import { useLocalStorage } from '@studio/util/hooks/useLocalStorage';
import { useIsMutating, useQueryClient } from '@tanstack/react-query';
import { AxiosError } from 'axios';
import { type FC, type FormEvent, useMemo } from 'react';
import { useForm } from 'react-hook-form';

const EDITABLE_FIELDS = [
  'type',
  'description',
  'default_sort',
  'is_favorite',
  'show_evaluations_over_time',
] as const satisfies readonly (keyof ExperimentResponse)[];

type EditableField = (typeof EDITABLE_FIELDS)[number];

function planSettingsEdit(
  row: ExperimentResponse,
  data: Pick<ExperimentUpdateRequest, EditableField>
) {
  const fields = EDITABLE_FIELDS.filter((key) => data[key] !== undefined && row[key] !== data[key]);
  if (!fields.length) {
    return;
  }

  const next = { ...row };
  for (const key of fields) {
    Object.assign(next, { [key]: data[key] });
  }

  const restore = (current: ExperimentResponse) => {
    // Do not overwrite a field that another cache update has already changed.
    let restored = current;
    const restoreField = <K extends EditableField>(key: K) => {
      if (current[key] === next[key]) {
        if (restored === current) {
          restored = { ...current };
        }
        restored[key] = row[key];
      }
    };
    fields.forEach(restoreField);
    return restored;
  };
  return { next, restore };
}

function leavesFilteredPage(
  filter: ListExperimentsParams['filter'],
  previous: ExperimentResponse,
  next: ExperimentResponse
) {
  return (['type', 'is_favorite', 'show_evaluations_over_time'] as const).some((key) => {
    const value = filter?.[key];
    if (typeof value === 'boolean') {
      return (previous[key] ?? false) !== (next[key] ?? false) && (next[key] ?? false) !== value;
    }
    return typeof value === 'string' && previous[key] !== next[key] && next[key] !== value;
  });
}

export interface ExperimentEditModalProps extends Pick<FormModalProps, 'open' | 'onClose'> {
  workspace: string;
  group: ExperimentResponse;
}

export const ExperimentEditModal: FC<ExperimentEditModalProps> = ({ open, ...props }) =>
  open ? <ExperimentEditForm key={props.group.id} {...props} /> : null;

// Each open session starts with the cached settings and keeps its draft through cache changes.
const ExperimentEditForm: FC<Omit<ExperimentEditModalProps, 'open'>> = ({
  onClose,
  workspace,
  group,
}) => {
  const toast = useToast();
  const queryClient = useQueryClient();

  const { control, handleSubmit } = useForm<ExperimentSettingsValues>({
    defaultValues: experimentSettingsFrom(group),
  });

  // Offer the group's discovered evaluators as first-class sort fields.
  const { data: experimentsPage } = useListEvaluations(workspace, {
    filter: { experiment_id: group.id },
    page_size: 100,
  });
  const evaluatorOptions = useMemo(
    () =>
      [
        ...new Set(
          (experimentsPage?.data ?? []).flatMap((e) => Object.keys(e.aggregate_scores ?? {}))
        ),
      ].sort(),
    [experimentsPage]
  );

  // `resolveTrendVisible` already retires a stored choice whose stamped flag no longer matches, which
  // covers the flag moving anywhere else — API, CLI, another tab. It cannot cover a round trip: turn
  // the flag off and back on and the stamp matches again, so a viewer who had hidden the chart would
  // watch the owner's edit do nothing. An explicit edit here is unambiguous, so drop the choice
  // outright. Deleting through the hook notifies the open page, so the chart follows without a reload.
  const [, , clearTrendChoice] = useLocalStorage(trendVisibilityStorageKey(group.id));

  const listQueries = { queryKey: getListExperimentsQueryKey(workspace) };
  const detailQuery = { queryKey: getGetExperimentQueryKey(workspace, group.name), exact: true };
  const mutationKey = experimentSettingsMutationKey(workspace, group.name);
  const mutationFilter = { mutationKey, exact: true };
  const isPending = useIsMutating(mutationFilter) > 0;
  const { mutateAsync: updateExperiment } = useUpdateExperiment<
    UpdateExperimentMutationError,
    (() => void)[]
  >({
    mutation: {
      mutationKey,
      onMutate: async ({ data }) => {
        await Promise.all([
          queryClient.cancelQueries(listQueries),
          queryClient.cancelQueries(detailQuery),
        ]);

        const undo: (() => void)[] = [];
        const matches = (row: ExperimentResponse) =>
          row.workspace === workspace && row.name === group.name && row.id === group.id;

        for (const [queryKey, page] of queryClient.getQueriesData<ExperimentResponsesPage>(
          listQueries
        )) {
          if (!page) {
            continue;
          }
          const index = page.data.findIndex(matches);
          const row = page.data[index];
          if (!row) {
            continue;
          }
          const change = planSettingsEdit(row, data);
          if (!change) {
            continue;
          }
          const params = queryKey[1] as ListExperimentsParams | undefined;
          const evicted = leavesFilteredPage(params?.filter, row, change.next);
          queryClient.setQueryData(queryKey, {
            ...page,
            data: evicted
              ? page.data.toSpliced(index, 1)
              : page.data.toSpliced(index, 1, change.next),
          });
          undo.push(() => {
            queryClient.setQueryData<ExperimentResponsesPage>(queryKey, (current) => {
              if (!current) {
                return current;
              }
              const currentIndex = current.data.findIndex(matches);
              const currentRow = current.data[currentIndex];
              if (!currentRow) {
                return evicted
                  ? { ...current, data: current.data.toSpliced(index, 0, row) }
                  : current;
              }
              const restored = change.restore(currentRow);
              return restored === currentRow
                ? current
                : { ...current, data: current.data.toSpliced(currentIndex, 1, restored) };
            });
          });
        }

        const detail = queryClient.getQueryData<ExperimentResponse>(detailQuery.queryKey);
        const change = detail && matches(detail) && planSettingsEdit(detail, data);
        if (change) {
          queryClient.setQueryData(detailQuery.queryKey, change.next);
          undo.push(() => {
            queryClient.setQueryData<ExperimentResponse>(detailQuery.queryKey, (current) =>
              current && matches(current) ? change.restore(current) : current
            );
          });
        }

        return undo;
      },
      onError: (_error, _variables, undo) => {
        undo?.forEach((restore) => restore());
      },
      onSettled: () => {
        void queryClient.invalidateQueries(listQueries);
        void queryClient.invalidateQueries(detailQuery);
      },
    },
  });

  const submit = async (values: ExperimentSettingsValues) => {
    if (queryClient.isMutating(mutationFilter)) {
      return;
    }
    try {
      await updateExperiment({
        workspace,
        name: group.name,
        data: {
          // Name is immutable for a group; send it unchanged so the update isn't treated as a rename.
          name: group.name,
          ...experimentSettingsPayload(values),
          description: values.description,
        },
      });
      if (values.showEvaluationsOverTime !== (group.show_evaluations_over_time ?? false)) {
        clearTrendChoice();
      }
      onClose();
    } catch (error) {
      const detail = error instanceof AxiosError ? error.response?.data?.detail : undefined;
      const message =
        typeof detail === 'string'
          ? detail
          : error instanceof Error
            ? error.message
            : 'Unknown error';
      toast.error(`Failed to update experiment: ${message}`);
    }
  };

  const onSubmit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault(); // FormModal doesn't preventDefault; without RHF's handler we must.
    void handleSubmit(submit)(e);
  };

  return (
    <FormModal
      title="Edit experiment"
      instruction="Update the experiment's description, default sort order, and presentation settings."
      submitButtonText={isPending ? 'Saving…' : 'Save'}
      disabled={isPending}
      loading={isPending}
      onSubmit={onSubmit}
      onClose={onClose}
      open
      className="w-[800px] min-h-[400px]"
    >
      <Stack gap="density-2xl" className="w-full">
        <FormField slotLabel="Name">
          <TextInput value={group.name} disabled />
        </FormField>
        <ExperimentSettingsFields
          control={control}
          names={EXPERIMENT_SETTINGS_NAMES}
          disabled={isPending}
          evaluatorOptions={evaluatorOptions}
        />
      </Stack>
    </FormModal>
  );
};
