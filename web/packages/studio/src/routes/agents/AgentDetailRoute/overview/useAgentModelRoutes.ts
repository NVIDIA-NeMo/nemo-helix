// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_NAMESPACE } from '@nemo/common/src/constants';
import { DEFAULT_LARGE_PAGE_SIZE } from '@nemo/common/src/constants/api';
import { useModelsListProviders } from '@nemo/sdk/generated/platform/model-providers';
import { getModelsGetModelQueryOptions } from '@nemo/sdk/generated/platform/models';
import {
  buildServedModelEntities,
  getAgentModelRoute,
  getModelEntityCandidates,
  getModelEntityKey,
  type ModelEntityRef,
} from '@studio/routes/agents/AgentDetailRoute/overview/agentModelRoute';
import { useQueries } from '@tanstack/react-query';
import { useMemo } from 'react';

export interface AgentModelRoute {
  name: string;
  href?: string;
}

export const useAgentModelRoutes = (workspace: string, modelNames: string[]): AgentModelRoute[] => {
  const hasModels = modelNames.length > 0 && !!workspace;
  const loadsDefaultProviders = hasModels && workspace !== DEFAULT_NAMESPACE;
  const { data: workspaceProviders, isPending: workspaceProvidersPending } = useModelsListProviders(
    workspace,
    { page_size: DEFAULT_LARGE_PAGE_SIZE },
    { query: { enabled: hasModels } }
  );
  const { data: defaultProviders, isPending: defaultProvidersPending } = useModelsListProviders(
    DEFAULT_NAMESPACE,
    { page_size: DEFAULT_LARGE_PAGE_SIZE },
    { query: { enabled: loadsDefaultProviders } }
  );
  const providersPending =
    workspaceProvidersPending || (loadsDefaultProviders && defaultProvidersPending);

  const candidates = [
    ...new Map(
      modelNames
        .flatMap((model) => getModelEntityCandidates(model, workspace))
        .map((candidate): [string, ModelEntityRef] => [getModelEntityKey(candidate), candidate])
    ).values(),
  ];
  const { keys: existingModelEntityKeys, pending: entitiesPending } = useQueries({
    queries: candidates.map((candidate) =>
      getModelsGetModelQueryOptions(candidate.workspace, candidate.name, undefined, {
        query: { enabled: hasModels, retry: false },
      })
    ),
    combine: (results) => ({
      keys: results.flatMap((result, index) =>
        result.isSuccess ? [getModelEntityKey(candidates[index])] : []
      ),
      pending: results.some((result) => result.isPending),
    }),
  });

  const lookupsPending = providersPending || entitiesPending;

  return useMemo(() => {
    if (lookupsPending) {
      return modelNames.map((name) => ({ name }));
    }
    const servedModelEntities = buildServedModelEntities([
      ...(workspaceProviders?.data ?? []),
      ...(workspace !== DEFAULT_NAMESPACE ? (defaultProviders?.data ?? []) : []),
    ]);
    const existingModelEntities = new Set(existingModelEntityKeys);
    return modelNames.map((name) => ({
      name,
      href: getAgentModelRoute(name, workspace, servedModelEntities, existingModelEntities),
    }));
  }, [
    lookupsPending,
    modelNames,
    workspace,
    workspaceProviders?.data,
    defaultProviders?.data,
    existingModelEntityKeys,
  ]);
};
