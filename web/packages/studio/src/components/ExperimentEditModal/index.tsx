// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FormModal, type FormModalProps } from '@nemo/common/src/components/FormModal';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { useListEvaluations } from '@nemo/sdk/generated/platform/evaluations';
import {
  getGetExperimentQueryKey,
  getListExperimentsQueryKey,
  getUpdateExperimentMutationKey,
  useUpdateExperiment,
  type UpdateExperimentMutationError,
} from '@nemo/sdk/generated/platform/experiments';
import type {
  ExperimentResponse,
  ExperimentResponsesPage,
} from '@nemo/sdk/generated/platform/schema';
import { FormField, Stack, TextInput } from '@nvidia/foundations-react-core';
import { trendVisibilityStorageKey } from '@studio/components/charts/ExperimentTrendChart/visibility';
import {
  EXPERIMENT_SETTINGS_NAMES,
  type ExperimentSettingsValues,
  experimentSettingsFrom,
  experimentSettingsPayload,
} from '@studio/components/evaluation/experimentSettings';
import { ExperimentSettingsFields } from '@studio/components/evaluation/ExperimentSettingsFields';
import { useLocalStorage } from '@studio/util/hooks/useLocalStorage';
import { useQueryClient } from '@tanstack/react-query';
import { AxiosError } from 'axios';
import { type FC, type FormEvent, useEffect, useMemo, useRef } from 'react';
import { useForm } from 'react-hook-form';

// eslint-disable-next-line react-refresh/only-export-components -- Shared with the detail route's pending guard.
export const experimentSettingsMutationKey = (workspace: string, name: string) =>
  [...getUpdateExperimentMutationKey(), workspace, name] as const;

const editableFields = [
  'type',
  'description',
  'default_sort',
  'is_favorite',
  'show_evaluations_over_time',
] as const satisfies readonly (keyof ExperimentResponse)[];

type EditableField = (typeof editableFields)[number];

export interface ExperimentEditModalProps extends Pick<FormModalProps, 'open' | 'onClose'> {
  workspace: string;
  group: ExperimentResponse;
}

export const ExperimentEditModal: FC<ExperimentEditModalProps> = ({
  open,
  onClose,
  workspace,
  group,
}) => {
  const toast = useToast();
  const queryClient = useQueryClient();

  const { control, handleSubmit, reset } = useForm<ExperimentSettingsValues>({
    defaultValues: experimentSettingsFrom(group),
  });

  // A cache update or rollback must not erase the open form's values before a retry.
  const formTarget = useRef<string | undefined>(undefined);
  useEffect(() => {
    const target = open ? group.id : undefined;
    if (target && target !== formTarget.current) {
      reset(experimentSettingsFrom(group));
    }
    formTarget.current = target;
  }, [open, group, reset]);

  // Offer the group's discovered evaluators as first-class sort fields (only fetched while open).
  const { data: experimentsPage } = useListEvaluations(
    workspace,
    { filter: { experiment_id: group.id }, page_size: 100 },
    { query: { enabled: open && !!group.id } }
  );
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
  const { mutateAsync: updateExperiment, isPending } = useUpdateExperiment<
    UpdateExperimentMutationError,
    (() => void)[]
  >({
    mutation: {
      mutationKey: experimentSettingsMutationKey(workspace, group.name),
      onMutate: async ({ data }) => {
        await Promise.all([
          queryClient.cancelQueries(listQueries),
          queryClient.cancelQueries(detailQuery),
        ]);

        const undo: (() => void)[] = [];
        const matches = (row: ExperimentResponse) =>
          row.workspace === workspace && row.name === group.name && row.id === group.id;

        const edit = (row: ExperimentResponse) => {
          const fields = editableFields.filter(
            (key) => (data[key] !== undefined || key === 'description') && row[key] !== data[key]
          );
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
        };

        for (const [queryKey, page] of queryClient.getQueriesData<ExperimentResponsesPage>(
          listQueries
        )) {
          if (!page) {
            continue;
          }
          const index = page.data.findIndex(matches);
          const row = page.data[index];
          const change = row && edit(row);
          if (!change) {
            continue;
          }
          queryClient.setQueryData(queryKey, {
            ...page,
            data: page.data.toSpliced(index, 1, change.next),
          });
          undo.push(() => {
            queryClient.setQueryData<ExperimentResponsesPage>(queryKey, (current) => {
              const index = current?.data.findIndex(matches) ?? -1;
              const row = current?.data[index];
              if (!current || !row) {
                return current;
              }
              const restored = change.restore(row);
              return restored === row
                ? current
                : { ...current, data: current.data.toSpliced(index, 1, restored) };
            });
          });
        }

        const detail = queryClient.getQueryData<ExperimentResponse>(detailQuery.queryKey);
        const change = detail && matches(detail) && edit(detail);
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
      onSettled: async () => {
        await Promise.all([
          queryClient.invalidateQueries(listQueries),
          queryClient.invalidateQueries(detailQuery),
        ]);
      },
    },
  });

  const submit = async (values: ExperimentSettingsValues) => {
    try {
      await updateExperiment({
        workspace,
        name: group.name,
        data: {
          // Name is immutable for a group; send it unchanged so the update isn't treated as a rename.
          name: group.name,
          // The endpoint replaces the whole group, so resend the producer-owned fields this
          // form doesn't edit; omitting them clears the group's summary and insight link.
          insight_id: group.insight_id,
          summary: group.summary,
          metadata: group.metadata,
          ...experimentSettingsPayload(values),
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
      open={open}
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
