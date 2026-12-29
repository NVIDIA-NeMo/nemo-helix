// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { getPartsFromNamedEntityRef } from '@nemo/common/src/namedEntity';
import { agentsListAgents } from '@nemo/sdk/generated/agents/agents';
import type { AgentFilter } from '@nemo/sdk/generated/agents/schema';
import { modelsListAdapters } from '@nemo/sdk/generated/platform/adapters';
import { filesListFilesets } from '@nemo/sdk/generated/platform/files';
import { jobsListJobs } from '@nemo/sdk/generated/platform/jobs';
import { modelsListModels } from '@nemo/sdk/generated/platform/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { HAS_BASE_MODEL } from '@studio/components/dataViews/CustomModelsDataView/constants';
import { CUSTOMIZER_ENABLED, MODEL_DETAILS_ENABLED } from '@studio/constants/environment';
import {
  getAgentDetailRoute,
  getBaseModelDetailRoute,
  getModelDetailRoute,
  getDatasetDetailRoute,
  getFilesetDetailRoute,
  getWorkspaceCustomizationJobListRoute,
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

type ModelsFilter = NonNullable<Parameters<typeof modelsListModels>[1]>['filter'];

/**
 * Joins the conditions with `$and` and sends them as JSON, as the Fine-tuning table does. The
 * SDK's query serializer drops array indices and turns `null` into an empty string, so an
 * object with `$and`, `$or` or `$eq: null` would reach the API mangled.
 */
const modelsFilter = (...conditions: (object | undefined)[]) => {
  const present = conditions.filter((condition) => condition !== undefined);
  if (present.length === 0) {
    return undefined;
  }
  return JSON.stringify(
    present.length === 1 ? present[0] : { $and: present }
  ) as unknown as ModelsFilter;
};

const fineTunedModelResult = (workspace: string, model: ModelEntity): ResourceResult => ({
  id: `resource.model.${model.name}`,
  name: model.name,
  path: MODEL_DETAILS_ENABLED
    ? getModelDetailRoute(workspace, model.name)
    : getWorkspaceCustomizationJobListRoute(workspace, { model: model.name }),
  updatedAt: model.updated_at,
});

/**
 * An adapter opens on its parent model's page, which may be in another workspace: the detail page
 * loads the model from the URL's workspace and finds the adapter on it. The API gives the parent
 * as `workspace/name`, or as its bare entity ID when the parent can't be found; an adapter
 * without a parent page is left out.
 */
const adapterResult = (adapter: Adapter): ResourceResult[] => {
  const parent = getPartsFromNamedEntityRef(adapter.model ?? '');
  if (!parent.workspace || !parent.name) {
    return [];
  }
  return [
    {
      id: `resource.adapter.${parent.workspace}/${parent.name}.${adapter.name}`,
      name: adapter.name,
      path: MODEL_DETAILS_ENABLED
        ? getModelDetailRoute(parent.workspace, parent.name, { adapterName: adapter.name })
        : getWorkspaceCustomizationJobListRoute(parent.workspace, {
            model: parent.name,
            adapter: adapter.name,
          }),
      updatedAt: adapter.updated_at,
    },
  ];
};

const byUpdatedAtDesc = (a: ResourceResult, b: ResourceResult) =>
  (b.updatedAt ? Date.parse(b.updatedAt) : 0) - (a.updatedAt ? Date.parse(a.updatedAt) : 0);

/** Fine-tuning output, which opens under Fine-tuning; only offered when Customizer is on. */
const FINE_TUNED_TYPE: ResourceType = {
  key: 'fine-tuned',
  label: 'Fine-tuned models',
  noun: 'fine-tuned model',
  icon: ENTITY_ICONS.baseModels,
  search: async (workspace, term, signal) => {
    // Fine-tuning produces two kinds of output: a full fine-tune is a model with `base_model`,
    // and a LoRA run is an adapter on its base model. Adapters have their own endpoint, so
    // they're searched by their own name rather than their base model's.
    const name = nameFilter(term);
    const [models, adapters] = await Promise.allSettled([
      modelsListModels(
        workspace,
        {
          page_size: RESOURCE_SEARCH_LIMIT,
          sort: SORT,
          filter: modelsFilter(name, HAS_BASE_MODEL),
        },
        signal
      ),
      modelsListAdapters(
        workspace,
        { page_size: RESOURCE_SEARCH_LIMIT, sort: SORT, ...(name ? { filter: name } : {}) },
        signal
      ),
    ]);
    // One failed list shouldn't hide the other's results; fail only when both do.
    if (models.status === 'rejected' && adapters.status === 'rejected') {
      throw models.reason;
    }
    return [
      ...(models.status === 'fulfilled' ? (models.value.data ?? []) : []).map((model) =>
        fineTunedModelResult(workspace, model)
      ),
      ...(adapters.status === 'fulfilled' ? (adapters.value.data ?? []) : []).flatMap(
        adapterResult
      ),
    ]
      .sort(byUpdatedAtDesc)
      .slice(0, RESOURCE_SEARCH_LIMIT);
  },
};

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
    // Without Customizer there's no Fine-tuning page, so every model is listed here and opens in
    // Model Catalog.
    label: CUSTOMIZER_ENABLED ? 'Base models' : 'Models',
    noun: 'model',
    icon: ENTITY_ICONS.baseModels,
    search: async (workspace, term, signal) => {
      // Models with `base_model` are fine-tuning output and are listed under Fine-tuned models.
      // A base model that merely carries LoRA adapters is still a base model, so it stays here.
      const filter = modelsFilter(
        nameFilter(term),
        CUSTOMIZER_ENABLED ? { 'data.base_model': { $eq: null } } : undefined
      );
      const { data } = await modelsListModels(
        workspace,
        { page_size: RESOURCE_SEARCH_LIMIT, sort: SORT, ...(filter ? { filter } : {}) },
        signal
      );
      return (data ?? [])
        .filter((model) => !CUSTOMIZER_ENABLED || !model.base_model)
        .map((model) => ({
          id: `resource.model.${model.name}`,
          name: model.name,
          path: getBaseModelDetailRoute(workspace, model.name),
          updatedAt: model.updated_at,
        }));
    },
  },
  ...(CUSTOMIZER_ENABLED ? [FINE_TUNED_TYPE] : []),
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
