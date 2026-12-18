// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { agentsListAgents } from '@nemo/sdk/generated/agents/agents';
import type { AgentFilter } from '@nemo/sdk/generated/agents/schema';
import { filesListFilesets } from '@nemo/sdk/generated/platform/files';
import { jobsListJobs } from '@nemo/sdk/generated/platform/jobs';
import { modelsListModels } from '@nemo/sdk/generated/platform/models';
import {
  getAgentDetailRoute,
  getBaseModelDetailRoute,
  getDatasetDetailRoute,
  getFilesetDetailRoute,
  getWorkspaceJobDetailRoute,
} from '@studio/routes/utils';
import { useQuery } from '@tanstack/react-query';
import type { FC } from 'react';
import { useDebounce } from 'use-debounce';

export const RESOURCE_SEARCH_LIMIT = 20;
const DEBOUNCE_MS = 150;

export interface ResourceResult {
  /** Stable across searches, so Recent can dedupe a resource found twice. */
  id: string;
  name: string;
  path: string;
  /** When the resource last changed (ISO), which is also the sort order. */
  updatedAt?: string;
}

type Search = (
  workspace: string,
  /** Empty lists the most recently updated few so users can browse. */
  term: string,
  signal: AbortSignal
) => Promise<ResourceResult[]>;

export interface ResourceType {
  /** What follows `/` in the palette, e.g. `/agents`. */
  key: string;
  label: string;
  /** Lowercase singular for prose, e.g. "agent". */
  noun: string;
  icon: FC<{ className?: string }>;
  search: Search;
}

// Every type lists the most recently updated first, so the timestamp shown on each row is the sort key.
const SORT = '-updated_at';

// The API's `$like` is a case-insensitive substring match, so the bare term needs no wildcards.
const nameFilter = (term: string) => (term ? { name: { $like: term } } : undefined);

export const RESOURCE_TYPES: readonly ResourceType[] = [
  {
    key: 'agents',
    label: 'Agents',
    noun: 'agent',
    icon: ENTITY_ICONS.agents,
    search: async (workspace, term, signal) => {
      // `AgentFilter` does not declare `name`, but the API filters on it (see `useAgentSearch`).
      const filter = nameFilter(term) as AgentFilter | undefined;
      const { data } = await agentsListAgents(
        workspace,
        { page_size: RESOURCE_SEARCH_LIMIT, sort: SORT, ...(filter ? { filter } : {}) },
        signal
      );
      return (data ?? []).flatMap((agent) =>
        agent.name
          ? [
              {
                id: `resource.agent.${agent.name}`,
                name: agent.name,
                path: getAgentDetailRoute(workspace, agent.name),
                updatedAt: agent.updated_at,
              },
            ]
          : []
      );
    },
  },
  {
    key: 'models',
    label: 'Models',
    noun: 'model',
    icon: ENTITY_ICONS.baseModels,
    search: async (workspace, term, signal) => {
      const filter = nameFilter(term);
      const { data } = await modelsListModels(
        workspace,
        { page_size: RESOURCE_SEARCH_LIMIT, sort: SORT, ...(filter ? { filter } : {}) },
        signal
      );
      return (data ?? []).map((model) => ({
        id: `resource.model.${model.name}`,
        name: model.name,
        path: getBaseModelDetailRoute(workspace, model.name),
        updatedAt: model.updated_at,
      }));
    },
  },
  {
    key: 'datasets',
    label: 'Datasets',
    noun: 'dataset',
    icon: ENTITY_ICONS.datasets,
    search: async (workspace, term, signal) => {
      const { data } = await filesListFilesets(
        workspace,
        {
          page_size: RESOURCE_SEARCH_LIMIT,
          sort: SORT,
          filter: { ...nameFilter(term), purpose: 'dataset' },
        },
        signal
      );
      return (data ?? []).map((fileset) => ({
        id: `resource.fileset.${fileset.name}`,
        name: fileset.name,
        path: getDatasetDetailRoute(workspace, fileset.name),
        updatedAt: fileset.updated_at,
      }));
    },
  },
  {
    key: 'filesets',
    label: 'Filesets',
    noun: 'fileset',
    icon: ENTITY_ICONS.filesets,
    search: async (workspace, term, signal) => {
      const filter = nameFilter(term);
      const { data } = await filesListFilesets(
        workspace,
        { page_size: RESOURCE_SEARCH_LIMIT, sort: SORT, ...(filter ? { filter } : {}) },
        signal
      );
      return (data ?? []).map((fileset) => ({
        id: `resource.fileset.${fileset.name}`,
        name: fileset.name,
        path: getFilesetDetailRoute(workspace, fileset.name),
        updatedAt: fileset.updated_at,
      }));
    },
  },
  {
    key: 'jobs',
    label: 'Jobs',
    noun: 'job',
    icon: ENTITY_ICONS.jobs,
    search: async (workspace, term, signal) => {
      const filter = nameFilter(term);
      const { data } = await jobsListJobs(
        workspace,
        { page_size: RESOURCE_SEARCH_LIMIT, sort: SORT, ...(filter ? { filter } : {}) },
        signal
      );
      return (data ?? []).map((job) => ({
        id: `resource.job.${job.name}`,
        name: job.name,
        path: getWorkspaceJobDetailRoute(workspace, job.name),
        updatedAt: job.updated_at,
      }));
    },
  },
];

/** Types whose key starts with the text typed after `/`, e.g. `ag` → Agents. */
export const matchResourceTypes = (text: string): ResourceType[] => {
  const prefix = text.trim().toLowerCase();
  return RESOURCE_TYPES.filter((type) => type.key.startsWith(prefix));
};

/**
 * Resolves the word typed after `/` to a type, accepting singular or plural ("agent", "agents").
 * Used when the user types `/agents ` and keeps going, without picking from the list.
 */
export const findResourceType = (word: string): ResourceType | undefined => {
  const lower = word.toLowerCase();
  return RESOURCE_TYPES.find((type) => type.key === lower || type.noun === lower);
};

/** Searches one resource type by name as the user types. */
export const useResourceSearch = (
  workspace: string | undefined,
  type: ResourceType | null,
  query: string
) => {
  const [term] = useDebounce(query.trim(), DEBOUNCE_MS);
  const enabled = !!workspace && type !== null;

  const { data, isFetching, isError } = useQuery({
    queryKey: ['command-palette', 'resources', type?.key, workspace, term],
    queryFn: ({ signal }) => (type ? type.search(workspace ?? '', term, signal) : []),
    enabled,
    staleTime: 30_000,
    retry: false,
    // Keep the last results on screen while the next keystroke's request is in flight, but
    // not another type's or workspace's: picking one of those would open the wrong page.
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[2] === type?.key && previousQuery?.queryKey[3] === workspace
        ? previous
        : undefined,
  });

  return {
    resources: enabled ? (data ?? []) : [],
    loading: enabled && isFetching,
    isError: enabled && isError,
  };
};
