// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import type { DeploymentIndicatorState } from '@studio/hooks/useModelDeploymentStatuses';
import { getWorkspaceDeploymentDetailsRoute } from '@studio/routes/utils';

/** What the deployment lineage card shows for each deployment state. */
export const getDeploymentCard = (
  state: DeploymentIndicatorState,
  isAdapter: boolean
): { value: string; note?: string; to?: string } => {
  switch (state.kind) {
    case 'served': {
      if (state.deploymentRef) {
        const { workspace, name } = getPartsFromReference(state.deploymentRef);
        return { value: name, to: getWorkspaceDeploymentDetailsRoute(workspace, name) };
      }
      return {
        value: state.providerRef ? getPartsFromReference(state.providerRef).name : 'External',
        note: 'Served by an external provider',
      };
    }
    case 'not-serving': {
      const { workspace, name, status_message: statusMessage } = state.deployment;
      return {
        value: name,
        to: getWorkspaceDeploymentDetailsRoute(workspace, name),
        note: statusMessage || 'Not serving yet',
      };
    }
    case 'adapter-not-loaded':
      return { value: 'Not loaded', note: "The model's deployment hasn't loaded this adapter" };
    case 'not-deployed':
      return isAdapter
        ? { value: 'Base not deployed', note: 'Deploy the base model to serve this adapter' }
        : { value: 'Not deployed', note: 'Deploy it to chat and serve inference' };
    default:
      return { value: 'Unknown', note: "Couldn't check where this is served" };
  }
};
