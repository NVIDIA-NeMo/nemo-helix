// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import {
  getAgentsListDeploymentsQueryKey,
  useAgentsCreateDeployment,
} from '@nemo/sdk/generated/agents/agent-deployments';
import { buildThenDeployNavigation } from '@studio/api/agents/buildThenDeploy';
import {
  type DeploymentPlan,
  type DeploymentTarget,
  deploymentTargetFormSchema,
  useDeploymentTarget,
} from '@studio/api/agents/useDeploymentTarget';
import { getAgentDetailRoute } from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { useCallback } from 'react';
import { useNavigate } from 'react-router';
import { z } from 'zod';

/** Form fields for a create flow that can also deploy; merge into the flow's own schema. */
export const deployOnCreateFormSchema = deploymentTargetFormSchema.extend({
  deploy: z.boolean().default(true),
});

export type DeployOnCreateFormData = z.infer<typeof deployOnCreateFormSchema>;

export const DEPLOY_ON_CREATE_FORM_DEFAULTS: DeployOnCreateFormData =
  deployOnCreateFormSchema.parse({});

export type DeployOnCreatePlan = DeploymentPlan;

export interface DeployOnCreate {
  target: DeploymentTarget;
  /** Whether submit must wait: a requested deployment cannot be planned until the runtimes are known. */
  blocksSubmit: (deploy: boolean) => boolean;
  /** The deployment to run once the agent exists, or null to only create it. */
  plan: (choice: DeployOnCreateFormData) => DeployOnCreatePlan | null;
  /** Whether a deployment request is in flight; callers hold submit until it settles. */
  isDeploying: boolean;
  /** Opens the new agent's page, deploying it first or handing an image build to that page. */
  openCreatedAgent: (
    workspace: string,
    agentName: string,
    plan: DeployOnCreatePlan | null
  ) => Promise<void>;
}

export const useDeployOnCreate = (
  workspace: string,
  { enabled }: { enabled: boolean }
): DeployOnCreate => {
  const toast = useToast();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const target = useDeploymentTarget(workspace, { enabled, agent: null });

  // Toasts live on the hook, not on mutate(): opening the new agent unmounts the caller.
  const { mutateAsync: deployAgent, isPending: isDeploying } = useAgentsCreateDeployment({
    mutation: {
      onSuccess: (deployment, { workspace: deploymentWorkspace }) => {
        toast.success(`Deploying agent "${deployment.agent}"`);
        void queryClient.invalidateQueries({
          queryKey: getAgentsListDeploymentsQueryKey(deploymentWorkspace),
        });
      },
      onError: (error, { data }) => {
        toast.error(
          `Agent "${data.agent}" was created, but deploying it failed: ${getErrorMessage(error) || 'unknown error'}`
        );
      },
    },
  });

  const { canDeploy, plan: planTarget, blocksSubmit: targetBlocksSubmit } = target;
  const plan = useCallback(
    (choice: DeployOnCreateFormData) => (choice.deploy && canDeploy ? planTarget(choice) : null),
    [canDeploy, planTarget]
  );
  // A new agent has nothing to load, so the mode does not change whether submit waits.
  const blocksSubmit = useCallback(
    (deploy: boolean) => deploy && targetBlocksSubmit('subprocess'),
    [targetBlocksSubmit]
  );

  const openCreatedAgent = useCallback(
    async (agentWorkspace: string, agentName: string, deployment: DeployOnCreatePlan | null) => {
      if (deployment?.buildImage) {
        // The build outlives the caller, so the agent's page runs it and deploys the tag.
        navigate(
          ...buildThenDeployNavigation(agentWorkspace, agentName, {
            mode: deployment.mode,
            ...(deployment.registry ? { registry: deployment.registry } : {}),
          })
        );
        return;
      }
      if (deployment) {
        // A failure is toasted by onError; the agent exists either way, so its page still opens.
        await deployAgent({
          workspace: agentWorkspace,
          data: {
            agent: agentName,
            deployment_mode: deployment.mode,
            ...(deployment.image ? { image: deployment.image } : {}),
          },
        }).catch(() => undefined);
      }
      navigate(getAgentDetailRoute(agentWorkspace, agentName));
    },
    [navigate, deployAgent]
  );

  return { target, blocksSubmit, plan, isDeploying, openCreatedAgent };
};
