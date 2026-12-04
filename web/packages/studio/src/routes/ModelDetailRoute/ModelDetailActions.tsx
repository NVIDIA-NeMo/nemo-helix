// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isBaseModel } from '@nemo/common/src/utils/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Button, Flex } from '@nvidia/foundations-react-core';
import { DeployModelCta } from '@studio/components/ModelChat/DeployModelCta';
import type { ModelLineage } from '@studio/hooks/useModelLineage';
import { type ModelDetailParent, ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';
import { DeploymentActions } from '@studio/routes/ModelDetailRoute/DeploymentTab/DeploymentActions';
import { DetailsActions } from '@studio/routes/ModelDetailRoute/DetailsTab/DetailsActions';
import {
  getFilesetRoute,
  getModelCompareRoute,
  getWorkspaceCustomizationJobDetailsRoute,
} from '@studio/routes/utils';
import type { FC } from 'react';
import { Link } from 'react-router';

export interface ModelDetailActionsProps {
  selectedTab: ModelDetailTab;
  parent: ModelDetailParent;
  model: ModelEntity;
  adapter: Adapter | null;
  lineage: ModelLineage;
  runEvaluationRoute: string;
}

export const ModelDetailActions: FC<ModelDetailActionsProps> = ({
  selectedTab,
  parent,
  model,
  adapter,
  lineage,
  runEvaluationRoute,
}) => {
  const { job, fileset } = lineage;

  const linkAction = (label: string, to: string) => (
    <Button color="brand" asChild>
      <Link to={to}>{label}</Link>
    </Button>
  );

  switch (selectedTab) {
    case ModelDetailTab.Details: {
      const modelRef = `${model.workspace}/${model.name}` as const;
      const isNotDeployed = lineage.baseDeployment.kind === 'not-deployed';
      // The Playground can only open a model, not one of its adapters, so an adapter's
      // page leaves it out rather than chatting with the base weights under its name.
      return (
        <Flex gap="density-sm">
          {!adapter && (
            <Button kind="secondary" asChild>
              <Link to={getModelCompareRoute(model.workspace, { model: modelRef })}>
                Open in Playground
              </Link>
            </Button>
          )}
          {/* An adapter is loaded by whatever serves its base model, which is `model`. */}
          {isNotDeployed && <DeployModelCta modelRef={modelRef} label="Deploy" />}
          {(adapter || !isBaseModel(model)) && linkAction('Run Evaluation', runEvaluationRoute)}
          {!adapter && isBaseModel(model) && parent === 'catalog' && (
            // Deploy takes the primary spot while nothing serves the model; Customize follows it.
            <DetailsActions
              model={model}
              canDelete={!model.model_providers?.length}
              showCustomize={!isNotDeployed}
            />
          )}
        </Flex>
      );
    }
    case ModelDetailTab.Deployment:
      return (
        <DeploymentActions model={model} adapter={adapter} deployment={lineage.baseDeployment} />
      );
    case ModelDetailTab.Evaluations:
      return linkAction('Run Evaluation', runEvaluationRoute);
    case ModelDetailTab.Files:
      return fileset
        ? linkAction(
            'Open Fileset',
            getFilesetRoute(fileset.workspace, `${fileset.workspace}/${fileset.name}`)
          )
        : null;
    case ModelDetailTab.Training:
    case ModelDetailTab.Logs:
      return job.jobName
        ? linkAction(
            'Open Job',
            getWorkspaceCustomizationJobDetailsRoute(job.workspace, job.jobName)
          )
        : null;
    default:
      return null;
  }
};
