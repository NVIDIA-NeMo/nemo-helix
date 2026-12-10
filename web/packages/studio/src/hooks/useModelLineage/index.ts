// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isNotFoundError } from '@nemo/common/src/api/common/utils';
import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import { useModelsGetModel } from '@nemo/sdk/generated/platform/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { useCustomizationJobForModel } from '@studio/hooks/useCustomizationJobForModel';
import { useLatestModelDeployment } from '@studio/hooks/useLatestModelDeployment';
import {
  type DeploymentIndicatorState,
  type DeploymentStatusTarget,
  useModelDeploymentStatuses,
} from '@studio/hooks/useModelDeploymentStatuses';
import { useMemo } from 'react';

export interface FilesetRef {
  workspace: string;
  name: string;
}

/** Parses a `workspace/name` fileset reference; a bare name lives in `fallbackWorkspace`. */
export const parseFilesetRef = (
  filesetRef: string | undefined,
  fallbackWorkspace: string
): FilesetRef | null => {
  if (!filesetRef) {
    return null;
  }
  if (!filesetRef.includes('/')) {
    return { workspace: fallbackWorkspace, name: filesetRef };
  }
  const { workspace, name } = getPartsFromReference(filesetRef);
  return workspace && name ? { workspace, name } : null;
};

export interface ModelLineage {
  model: ModelEntity | undefined;
  /** Null on a model page, or when the named adapter is missing from the model. */
  adapter: Adapter | null;
  isLoading: boolean;
  isError: boolean;
  /** The model loaded but has no adapter with the requested name. */
  isAdapterMissing: boolean;
  /** Link to the job in `workspace`: it is the entity's own, not necessarily the page's. */
  job: { jobName: string | undefined; workspace: string; isLoading: boolean };
  /** Null when the entity records no fileset. */
  fileset: FilesetRef | null;
  deployment: DeploymentIndicatorState;
  /** What serves the base model: `deployment` on a model page, its model's on an adapter page. */
  baseDeployment: DeploymentIndicatorState;
}

const TARGET_KEY = 'lineage';
const BASE_KEY = 'base';

/**
 * Resolves what a model or adapter is linked to: the customization job that produced it,
 * the fileset holding its weights, and the deployment serving it. Each link resolves on its
 * own, so callers can show each one as soon as it arrives.
 *
 * Deployment state is the same one the models list shows, so the two never disagree; an
 * adapter is served through its model's providers and can be `adapter-not-loaded`. Where
 * the models list would say nothing serves it, a deployment bound to the model through its
 * config shows up as `not-serving`: one still starting, or one that failed.
 */
export const useModelLineage = (
  workspace: string,
  modelName: string,
  adapterName?: string,
  options?: { fallbackWorkspace?: string }
): ModelLineage => {
  const primary = useModelsGetModel(workspace, modelName, undefined, {
    query: { enabled: Boolean(workspace && modelName), retry: false },
  });
  const fallbackWorkspace =
    options?.fallbackWorkspace !== workspace ? options?.fallbackWorkspace : undefined;
  const isFallback = Boolean(fallbackWorkspace) && isNotFoundError(primary.error);
  const fallback = useModelsGetModel(fallbackWorkspace ?? '', modelName, undefined, {
    query: { enabled: isFallback && Boolean(modelName), retry: false },
  });
  const { data: model, isLoading, isError } = isFallback ? fallback : primary;

  const adapter = adapterName
    ? (model?.adapters?.find((candidate) => candidate.name === adapterName) ?? null)
    : null;
  const subject = adapterName ? adapter : model;
  const isAdapterMissing = Boolean(adapterName && model && !adapter);

  const job = useCustomizationJobForModel(subject);

  const targets = useMemo<DeploymentStatusTarget[]>(() => {
    if (!model || !subject) {
      return [];
    }
    return adapter
      ? [
          { key: TARGET_KEY, model, adapter },
          { key: BASE_KEY, model },
        ]
      : [{ key: TARGET_KEY, model }];
  }, [model, subject, adapter]);
  const statuses = useModelDeploymentStatuses(targets);

  const baseState = statuses.get(adapter ? BASE_KEY : TARGET_KEY);
  const latest = useLatestModelDeployment(model, { isServed: baseState?.kind === 'served' });

  const resolve = (state: DeploymentIndicatorState | undefined): DeploymentIndicatorState => {
    if (!state) {
      return isLoading ? { kind: 'loading' } : { kind: 'unknown' };
    }
    if (state.kind !== 'not-deployed') {
      return state;
    }
    if (latest.isLoading) {
      return { kind: 'loading' };
    }
    return latest.deployment ? { kind: 'not-serving', deployment: latest.deployment } : state;
  };
  const deployment = resolve(statuses.get(TARGET_KEY));
  const baseDeployment = adapter ? resolve(baseState) : deployment;

  return {
    model,
    adapter,
    isLoading,
    isError,
    isAdapterMissing,
    job: { ...job, workspace: subject?.workspace ?? workspace },
    fileset: parseFilesetRef(subject?.fileset, subject?.workspace ?? workspace),
    deployment,
    baseDeployment,
  };
};
