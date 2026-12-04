// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/* eslint-disable react-refresh/only-export-components -- a hook module that also exports its tuning constants */

import { jsonFilter, withOperators } from '@nemo/common/src/api/filterOperators';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { useAgentsListAgents } from '@nemo/sdk/generated/agents/agents';
import { useEvalsListEvaluateJobs } from '@nemo/sdk/generated/evals/evals-plugin-jobs-routes';
import type { EvaluateJobsListFilter } from '@nemo/sdk/generated/evals/schema';
import { useFilesListFilesets } from '@nemo/sdk/generated/platform/files';
import { useJobsListJobs } from '@nemo/sdk/generated/platform/jobs';
import { useModelsListModels } from '@nemo/sdk/generated/platform/models';
import type { FilesetFilter, FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { FilesetPurpose } from '@nemo/sdk/generated/platform/schema/FilesetPurpose';
import { NOT_AGENT_TRIGGERED } from '@studio/api/evaluation/modelEvaluationFilter';
import type { CommandItem } from '@studio/components/CommandPalette/types';
import { VISIBLE_PURPOSES } from '@studio/components/FilesetsTable/constants';
import { EVALS_ENABLED } from '@studio/constants/environment';
import { usePluginInstalled } from '@studio/plugins/PluginContext';
import { iconColorClass } from '@studio/routes/constants';
import {
  getAgentDetailRoute,
  getDatasetDetailRoute,
  getEvaluationResultDetailsRoute,
  getFilesetDetailRoute,
  getWorkspaceBaseModelsRoute,
  getWorkspaceJobDetailRoute,
} from '@studio/routes/utils';
import { useMemo } from 'react';
import { useDebounce } from 'use-debounce';

/** Shorter queries match too much to be worth five list requests. */
export const ENTITY_SEARCH_MIN_LENGTH = 2;
export const ENTITY_SEARCH_DEBOUNCE_MS = 250;
/** Matches shown per entity type. */
export const ENTITY_SEARCH_LIMIT = 5;
/** The agents API has no name filter, so the palette reads one page and matches names itself. */
export const AGENT_SEARCH_PAGE_SIZE = 100;
const SEARCH_STALE_TIME_MS = 30_000;

export const ENTITY_GROUPS = {
  models: 'Models',
  datasets: 'Datasets',
  filesets: 'Filesets',
  evaluations: 'Model Evaluations',
  jobs: 'Jobs',
  agents: 'Agents',
} as const;

const ModelIcon = ENTITY_ICONS.baseModels;
const DatasetIcon = ENTITY_ICONS.datasets;
const FilesetIcon = ENTITY_ICONS.filesets;
const EvaluationIcon = ENTITY_ICONS.evaluationResults;
const JobIcon = ENTITY_ICONS.jobs;
const AgentIcon = ENTITY_ICONS.agents;

const isDataset = (fileset: FilesetOutput) => fileset.purpose === FilesetPurpose.dataset;

export interface EntitySearchResult {
  readonly commands: CommandItem[];
  /** True while the typed query hasn't settled or any list request is in flight. */
  readonly isSearching: boolean;
}

/**
 * Name matches for `query` from the workspace's models, datasets and filesets, model evaluations,
 * jobs and agents, as palette commands that open each entity's page. Requests wait for the query
 * to settle and reach two characters, and run only while `enabled` (the palette is open).
 *
 * Every list endpoint takes `filter[name][$like]` except agents, which has no name filter: that
 * one reads the first {@link AGENT_SEARCH_PAGE_SIZE} agents and matches in the browser.
 */
export const useEntitySearchCommands = (
  workspace: string,
  query: string,
  enabled: boolean
): EntitySearchResult => {
  const trimmed = query.trim();
  const [debounced] = useDebounce(trimmed, ENTITY_SEARCH_DEBOUNCE_MS);
  const term = debounced.length >= ENTITY_SEARCH_MIN_LENGTH ? debounced : '';
  const active = enabled && term !== '';
  const agentsInstalled = usePluginInstalled('agents');

  const queryOptions = { enabled: active, staleTime: SEARCH_STALE_TIME_MS };
  const byName = { name: { $like: term } };

  const models = useModelsListModels(
    workspace,
    { page_size: ENTITY_SEARCH_LIMIT, filter: byName },
    { query: queryOptions }
  );
  const filesets = useFilesListFilesets(
    workspace,
    {
      // Datasets and other filesets share this endpoint, so ask for enough to fill both groups.
      page_size: ENTITY_SEARCH_LIMIT * 2,
      filter: withOperators<FilesetFilter>({ ...byName, purpose: { $in: [...VISIBLE_PURPOSES] } }),
    },
    { query: queryOptions }
  );
  const evaluations = useEvalsListEvaluateJobs(
    workspace,
    {
      page_size: ENTITY_SEARCH_LIMIT,
      filter: jsonFilter<EvaluateJobsListFilter>({ $and: [NOT_AGENT_TRIGGERED, byName] }),
    },
    { query: { ...queryOptions, enabled: active && EVALS_ENABLED } }
  );
  const jobs = useJobsListJobs(
    workspace,
    { page_size: ENTITY_SEARCH_LIMIT, filter: byName },
    { query: queryOptions }
  );
  const agents = useAgentsListAgents(
    workspace,
    { page_size: AGENT_SEARCH_PAGE_SIZE },
    { query: { ...queryOptions, enabled: active && agentsInstalled } }
  );

  const commands = useMemo<CommandItem[]>(() => {
    if (!active) return [];
    const needle = term.toLowerCase();
    const filesetList = filesets.data?.data ?? [];

    return [
      ...(models.data?.data ?? []).map((model) => ({
        id: `model:${model.name}`,
        label: model.name,
        group: ENTITY_GROUPS.models,
        icon: <ModelIcon className={iconColorClass} />,
        href: getWorkspaceBaseModelsRoute(workspace, { model: model.name }),
      })),
      ...filesetList
        .filter(isDataset)
        .slice(0, ENTITY_SEARCH_LIMIT)
        .map((fileset) => ({
          id: `dataset:${fileset.name}`,
          label: fileset.name,
          group: ENTITY_GROUPS.datasets,
          icon: <DatasetIcon className={iconColorClass} />,
          href: getDatasetDetailRoute(workspace, fileset.name),
        })),
      ...filesetList
        .filter((fileset) => !isDataset(fileset))
        .slice(0, ENTITY_SEARCH_LIMIT)
        .map((fileset) => ({
          id: `fileset:${fileset.name}`,
          label: fileset.name,
          group: ENTITY_GROUPS.filesets,
          description: fileset.purpose,
          icon: <FilesetIcon className={iconColorClass} />,
          href: getFilesetDetailRoute(workspace, fileset.name),
        })),
      ...(evaluations.data?.data ?? []).map((job) => ({
        id: `evaluation:${job.name}`,
        label: job.name,
        group: ENTITY_GROUPS.evaluations,
        icon: <EvaluationIcon className={iconColorClass} />,
        href: getEvaluationResultDetailsRoute(workspace, job.name),
      })),
      ...(jobs.data?.data ?? []).map((job) => ({
        id: `job:${job.name}`,
        label: job.name,
        group: ENTITY_GROUPS.jobs,
        description: job.status,
        icon: <JobIcon className={iconColorClass} />,
        href: getWorkspaceJobDetailRoute(workspace, job.name),
      })),
      ...(agents.data?.data ?? [])
        .flatMap(({ name }) => (name && name.toLowerCase().includes(needle) ? [name] : []))
        .slice(0, ENTITY_SEARCH_LIMIT)
        .map((name) => ({
          id: `agent:${name}`,
          label: name,
          group: ENTITY_GROUPS.agents,
          icon: <AgentIcon className={iconColorClass} />,
          href: getAgentDetailRoute(workspace, name),
        })),
    ];
  }, [
    active,
    term,
    workspace,
    models.data,
    filesets.data,
    evaluations.data,
    jobs.data,
    agents.data,
  ]);

  const isDebouncing =
    enabled && trimmed.length >= ENTITY_SEARCH_MIN_LENGTH && trimmed !== debounced;
  const isFetching =
    active && [models, filesets, evaluations, jobs, agents].some((result) => result.isFetching);

  return { commands, isSearching: isDebouncing || isFetching };
};
