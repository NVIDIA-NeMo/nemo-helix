// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import type { DeploymentIndicatorState } from '@studio/hooks/useModelDeploymentStatuses';
import { getWorkspaceDeploymentDetailsRoute } from '@studio/routes/utils';

export interface DeploymentLink {
  label: string;
  /** The deployment's own page, when there is one to open. */
  to?: string;
}

/** What serves the model or adapter, named for the Lineage section. */
export const getDeploymentLink = (
  state: DeploymentIndicatorState,
  isAdapter: boolean
): DeploymentLink => {
  switch (state.kind) {
    case 'served': {
      if (state.deploymentRef) {
        const { workspace, name } = getPartsFromReference(state.deploymentRef);
        return { label: name, to: getWorkspaceDeploymentDetailsRoute(workspace, name) };
      }
      return {
        label: state.providerRef ? getPartsFromReference(state.providerRef).name : 'External',
      };
    }
    case 'not-serving': {
      const { workspace, name } = state.deployment;
      return { label: name, to: getWorkspaceDeploymentDetailsRoute(workspace, name) };
    }
    case 'adapter-not-loaded':
      return { label: 'Not loaded' };
    case 'not-deployed':
      return { label: isAdapter ? 'Base not deployed' : 'Not deployed' };
    case 'loading':
      return { label: 'Checking…' };
    case 'unknown':
      return { label: 'Unknown' };
  }
};
