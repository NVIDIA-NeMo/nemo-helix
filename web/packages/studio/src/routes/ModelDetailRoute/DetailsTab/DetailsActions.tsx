// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getBaseModelsQueryKeyPrefix } from '@nemo/common/src/api/entity-store/useBaseModels';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { getURNFromNamedEntityRef } from '@nemo/common/src/namedEntity';
import { hasModelProvider, isBaseModel } from '@nemo/common/src/utils/models';
import {
  getModelsListModelsQueryKey,
  useModelsDeleteModel,
} from '@nemo/sdk/generated/platform/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Button, Flex } from '@nvidia/foundations-react-core';
import { DeployModelCta } from '@studio/components/ModelChat/DeployModelCta';
import { CUSTOMIZER_ENABLED } from '@studio/constants/environment';
import { DELETE_MODEL_DESCRIPTION } from '@studio/constants/models';
import { canFineTuneModel } from '@studio/hooks/useModelCustomizationEligibility';
import type { DeploymentIndicatorState } from '@studio/hooks/useModelDeploymentStatuses';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import type { ModelDetailParent } from '@studio/routes/ModelDetailRoute/constants';
import {
  getModelCompareRoute,
  getNewCustomizationFormRoute,
  getWorkspaceBaseModelsRoute,
} from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, useState } from 'react';
import { useNavigate } from 'react-router';

export interface DetailsActionsProps {
  model: ModelEntity;
  adapter: Adapter | null;
  parent: ModelDetailParent;
  /** What serves the base model; an adapter is loaded by whatever serves `model`. */
  baseDeployment: DeploymentIndicatorState;
  runEvaluationRoute: string;
}

/**
 * Header actions for the Details tab. Try it out first: Open in Playground once it is served,
 * Deploy while it is not. A catalog model offers Customize once deployed, and Delete in an
 * overflow menu while no provider serves it.
 */
export const DetailsActions: FC<DetailsActionsProps> = ({
  model,
  adapter,
  parent,
  baseDeployment,
  runEvaluationRoute,
}) => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { mutateAsync: deleteModel } = useModelsDeleteModel();
  const [isDeleteOpen, setIsDeleteOpen] = useState(false);

  const modelRef = `${model.workspace}/${model.name}` as const;
  const isDeployed = baseDeployment.kind !== 'not-deployed';
  const isCatalogModel = parent === 'catalog' && !adapter;
  // The Playground opens a model, not one of its adapters, and only once something serves it.
  const showPlayground = !adapter && hasModelProvider(model);
  // A base model has no evaluations of its own until it is customized.
  const showRunEvaluation = Boolean(adapter) || !isBaseModel(model);
  const showCustomize = isCatalogModel && CUSTOMIZER_ENABLED && isDeployed;
  // A model can only be deleted while no provider serves it.
  const canDelete = isCatalogModel && !hasModelProvider(model);

  const handleDelete = async () => {
    await deleteModel({ workspace: model.workspace, name: model.name });
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: getModelsListModelsQueryKey(model.workspace, {}) }),
      queryClient.invalidateQueries({ queryKey: getBaseModelsQueryKeyPrefix(model.workspace) }),
    ]);
    navigate(getWorkspaceBaseModelsRoute(workspace), { replace: true });
    return true;
  };

  return (
    <Flex gap="density-sm" align="center">
      {showPlayground && (
        <Button kind="secondary" asChild>
          <Link to={getModelCompareRoute(model.workspace, { model: modelRef })}>
            Open in Playground
          </Link>
        </Button>
      )}
      {showRunEvaluation && (
        <Button kind="secondary" asChild>
          <Link to={runEvaluationRoute}>Run Evaluation</Link>
        </Button>
      )}
      {!isDeployed && (
        <DeployModelCta modelRef={modelRef} label={adapter ? 'Deploy base model' : 'Deploy'} />
      )}
      {showCustomize &&
        (canFineTuneModel(model) ? (
          <Button color="brand" asChild>
            <Link
              to={getNewCustomizationFormRoute(workspace, {
                model: getURNFromNamedEntityRef(model),
              })}
            >
              Customize
            </Link>
          </Button>
        ) : (
          <Button color="brand" disabled>
            Customize
          </Button>
        ))}
      {canDelete && (
        <>
          <QuickActionsMenuRoot
            actions={[]}
            deleteAction={{ onSelect: () => setIsDeleteOpen(true) }}
            ariaLabel="More actions"
          />
          {isDeleteOpen && (
            <DeleteConfirmationModal
              open
              entity="model"
              ids={[model.name]}
              description={DELETE_MODEL_DESCRIPTION}
              onClose={() => setIsDeleteOpen(false)}
              onDelete={handleDelete}
            />
          )}
        </>
      )}
    </Flex>
  );
};
