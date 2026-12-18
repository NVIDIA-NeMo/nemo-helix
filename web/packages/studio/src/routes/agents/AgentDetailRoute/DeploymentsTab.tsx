// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { Banner, Stack, Text } from '@nvidia/foundations-react-core';
import type { AgentSpecSource } from '@studio/api/agents/useAgentSpecFileset';
import { DetailPanel } from '@studio/components/DetailPanel';
import type { PendingImageBuild } from '@studio/routes/agents/AgentDetailRoute/BuildThenDeploy';
import { DeploymentRow } from '@studio/routes/agents/AgentDetailRoute/components/DeploymentRow';
import { PendingImageBuildRow } from '@studio/routes/agents/AgentDetailRoute/components/PendingImageBuildRow';
import { NoHealthyDeploymentsBanner } from '@studio/routes/agents/AgentDetailRoute/NoHealthyDeploymentsBanner';
import type { FC } from 'react';

interface DeploymentsTabProps {
  agentName?: string;
  deployments: AgentDeployment[];
  isDeploymentsLoading: boolean;
  isDeploying: boolean;
  onDeploy: () => void;
  onChat: (deployment: AgentDeployment) => void;
  onDelete: (deployment: AgentDeployment) => void;
  onViewLogs: (deployment: AgentDeployment) => void;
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

/** Deployments list with per-deployment actions. */
export const DeploymentsTab: FC<DeploymentsTabProps> = ({
  agentName,
  deployments,
  isDeploymentsLoading,
  isDeploying,
  onDeploy,
  onChat,
  onDelete,
  onViewLogs,
  canDeploy,
  isAgentPending,
  specSource,
  workspace,
  pendingBuild,
  buildError,
  onDismissBuildError,
}) => (
  <Stack gap="5" className="w-full">
    {buildError ? (
      <Banner kind="inline" status="error" onClose={onDismissBuildError}>
        <Text className="whitespace-pre-line">{buildError}</Text>
      </Banner>
    ) : null}
    <DetailPanel title="Deployments" flush>
      {pendingBuild ? <PendingImageBuildRow workspace={workspace} build={pendingBuild} /> : null}
      {!isDeploymentsLoading && deployments.length === 0 ? (
        pendingBuild ? null : (
          <div className="p-4">
            <NoHealthyDeploymentsBanner
              agentName={agentName}
              isDeploying={isDeploying}
              onDeploy={onDeploy}
              canDeploy={canDeploy}
              isAgentPending={isAgentPending}
              message="No deployments for this agent."
            />
          </div>
        )
      ) : (
        <Stack gap="0">
          {deployments.map((deployment, index) => (
            <DeploymentRow
              key={deployment.name}
              deployment={deployment}
              isFirst={index === 0 && !pendingBuild}
              specSource={specSource}
              onChat={onChat}
              onDelete={onDelete}
              onViewLogs={onViewLogs}
            />
          ))}
        </Stack>
      )}
    </DetailPanel>
  </Stack>
);
