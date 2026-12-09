// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_NAMESPACE } from '@nemo/common/src/constants';
import { getPartsFromNamedEntityRef } from '@nemo/common/src/namedEntity';
import type { ModelProvider } from '@nemo/sdk/generated/platform/schema/ModelProvider';
import { getBaseModelDetailRoute } from '@studio/routes/utils';

export interface ModelEntityRef {
  workspace: string;
  name: string;
}

export const stripWorkspacePrefix = (model: string, workspace: string): string =>
  model.startsWith(`${workspace}/`) ? model.slice(workspace.length + 1) : model;

export const getModelEntityKey = ({ workspace, name }: ModelEntityRef): string =>
  `${workspace}/${name}`;

export const getModelEntityCandidates = (model: string, workspace: string): ModelEntityRef[] => {
  const name = stripWorkspacePrefix(model, workspace);
  const parts = name.split('/');
  if (parts.length === 1) {
    return workspace === DEFAULT_NAMESPACE
      ? [{ workspace, name }]
      : [
          { workspace, name },
          { workspace: DEFAULT_NAMESPACE, name },
        ];
  }
  if (parts.length === 2 && parts[0] && parts[1]) {
    return [{ workspace: parts[0], name: parts[1] }];
  }
  return [];
};

export const buildServedModelEntities = (providers: ModelProvider[]): Map<string, string> => {
  const servedModelEntities = new Map<string, string>();
  for (const provider of providers) {
    for (const served of provider.served_models ?? []) {
      if (served.model_entity_id && !servedModelEntities.has(served.served_model_name)) {
        servedModelEntities.set(served.served_model_name, served.model_entity_id);
      }
    }
  }
  return servedModelEntities;
};

const getModelEntityRoute = (entity: ModelEntityRef, workspace: string): string =>
  getBaseModelDetailRoute(
    entity.workspace === DEFAULT_NAMESPACE ? workspace : entity.workspace,
    entity.name
  );

export const getAgentModelRoute = (
  model: string,
  workspace: string,
  servedModelEntities: Map<string, string>,
  existingModelEntities: Set<string>
): string | undefined => {
  const existing = getModelEntityCandidates(model, workspace).find((candidate) =>
    existingModelEntities.has(getModelEntityKey(candidate))
  );
  if (existing) {
    return getModelEntityRoute(existing, workspace);
  }
  const entityId =
    servedModelEntities.get(model) ??
    servedModelEntities.get(stripWorkspacePrefix(model, workspace));
  if (!entityId) {
    return undefined;
  }
  const entity = getPartsFromNamedEntityRef(entityId);
  if (!entity.name) {
    return undefined;
  }
  return getModelEntityRoute({ workspace: entity.workspace, name: entity.name }, workspace);
};
