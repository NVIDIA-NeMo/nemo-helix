// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { Banner, Block, Stack } from '@nvidia/foundations-react-core';
import type { AgentSpecSource } from '@studio/api/agents/useAgentSpecFileset';
import { DetailPanel } from '@studio/components/DetailPanel';
import type { PendingImageBuild } from '@studio/routes/agents/AgentDetailRoute/BuildThenDeploy';
import { DeploymentDetail } from '@studio/routes/agents/AgentDetailRoute/components/DeploymentDetail';
import { PendingImageBuildRow } from '@studio/routes/agents/AgentDetailRoute/components/PendingImageBuildRow';
import { NoHealthyDeploymentsBanner } from '@studio/routes/agents/AgentDetailRoute/NoHealthyDeploymentsBanner';
import type { FC } from 'react';

interface DeploymentsTabProps {
  agentName?: string;
  selectedDeployment?: AgentDeployment;
  isDeploymentsLoading: boolean;
  isDeploying: boolean;
  onDeploy: () => void;
  onChat: (deployment: AgentDeployment) => void;
  onDelete: (deployment: AgentDeployment) => void;
  /** Deploying requires a Platform-managed agent config (Fabric integration). */
  canDeploy: boolean;
  isAgentPending?: boolean;
  /** Where the agent's files come from, to link each staged commit and mark stale ones. */
  specSource?: AgentSpecSource;
  workspace: string;
  /** An image being built for a deployment that does not exist yet. */
  pendingBuild?: PendingImageBuild;
  /** Why the last image build could not start. */
  buildError?: string;
  onDismissBuildError?: () => void;
}

/** The header's selected deployment: its metadata, actions, and live logs. */
export const DeploymentsTab: FC<DeploymentsTabProps> = ({
  agentName,
  selectedDeployment,
  isDeploymentsLoading,
  isDeploying,
  onDeploy,
  onChat,
  onDelete,
  canDeploy,
  isAgentPending,
  specSource,
  workspace,
  pendingBuild,
  buildError,
  onDismissBuildError,
}) => {
  const isEmpty = !isDeploymentsLoading && !selectedDeployment;

  return (
    <Stack gap="5" className="h-full min-h-0 w-full">
      {buildError ? (
        <Banner kind="inline" status="error" className="shrink-0" onClose={onDismissBuildError}>
          {buildError}
        </Banner>
      ) : null}
      {pendingBuild ? (
        <Block className="shrink-0 rounded-xl border border-base bg-surface-raised">
          <PendingImageBuildRow workspace={workspace} build={pendingBuild} />
        </Block>
      ) : null}
      {isEmpty && !pendingBuild ? (
        <DetailPanel title="Deployments">
          <NoHealthyDeploymentsBanner
            agentName={agentName}
            isDeploying={isDeploying}
            onDeploy={onDeploy}
            canDeploy={canDeploy}
            isAgentPending={isAgentPending}
            message="No deployments yet. Deploy this agent to chat with it and see its logs here."
          />
        </DetailPanel>
      ) : null}
      {selectedDeployment ? (
        <Block className="min-h-0 flex-1 rounded-xl border border-base bg-surface-raised">
          <DeploymentDetail
            workspace={workspace}
            deployment={selectedDeployment}
            specSource={specSource}
            onChat={onChat}
            onDelete={onDelete}
          />
        </Block>
      ) : null}
    </Stack>
  );
};
