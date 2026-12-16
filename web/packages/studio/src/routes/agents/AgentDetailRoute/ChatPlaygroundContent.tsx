// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { describeChatError } from '@nemo/common/src/components/AssistantChat/describeChatError';
import type { AgentConfig } from '@nemo/common/src/utils/agents';
import { handleGenericError } from '@nemo/common/src/utils/logger';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { Banner, Block, Stack } from '@nvidia/foundations-react-core';
import { useAgentChatSession } from '@studio/api/agents/useAgentChatSession';
import { useMcpStatus } from '@studio/api/agents/useMcpStatus';
import { ModelChat } from '@studio/components/ModelChat';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { useAgentModelsChatStatus } from '@studio/hooks/useAgentModelsChatStatus';
import { LeaveRunningChatGuard } from '@studio/routes/agents/AgentDetailRoute/LeaveRunningChatGuard';
import {
  NO_HEALTHY_DEPLOYMENTS_MESSAGE,
  NoHealthyDeploymentsBanner,
} from '@studio/routes/agents/AgentDetailRoute/NoHealthyDeploymentsBanner';
import { useCallback, useState, type FC, type RefObject } from 'react';

interface ChatPlaygroundContentProps {
  workspace: string;
  agentName?: string;
  /** The header's selection, any status; chat is only enabled when it is running. */
  deployment?: AgentDeployment;
  hasHealthyDeployments: boolean;
  isDeploymentsLoading: boolean;
  isDeploying: boolean;
  chatAreaRef: RefObject<HTMLDivElement | null>;
  onDeploy: () => void;
  /** Deploying requires a Platform-managed agent config (Fabric integration). */
  canDeploy: boolean;
  isAgentPending?: boolean;
}

const chatEmptyState = (message: string | undefined) =>
  message ? { slotHeading: 'Chat Unavailable', slotSubheading: message } : undefined;

export const ChatPlaygroundContent: FC<ChatPlaygroundContentProps> = ({
  workspace,
  agentName,
  deployment,
  hasHealthyDeployments,
  isDeploymentsLoading,
  isDeploying,
  chatAreaRef,
  onDeploy,
  canDeploy,
  isAgentPending,
}) => {
  const chatDeployment = deployment?.status === 'running' ? deployment : undefined;
  const showBanner = !isDeploymentsLoading && !chatDeployment;
  const unavailableMessage =
    deployment && hasHealthyDeployments
      ? `${deployment.name} is ${deployment.status ?? 'unavailable'}. Switch to a running deployment to chat.`
      : NO_HEALTHY_DEPLOYMENTS_MESSAGE;
  const modelsChat = useAgentModelsChatStatus(chatDeployment?.config as AgentConfig | undefined);
  const modelUnavailableMessage =
    chatDeployment && modelsChat.status !== 'enabled'
      ? (modelsChat.reason ?? 'The provider serving its model is still starting.')
      : undefined;
  const { data: mcpStatus } = useMcpStatus(workspace, chatDeployment?.name);
  const downServers = mcpStatus?.servers.filter(
    ({ state }) => state === 'failed' || state === 'unresolved'
  );
  const {
    extraHeaders,
    isPending: isSessionPending,
    resetSession,
    recoverFromError,
  } = useAgentChatSession(workspace, modelUnavailableMessage ? undefined : chatDeployment);
  const [isRunning, setIsRunning] = useState(false);

  const handleChatError = useCallback(
    (error: Error) => {
      if (!recoverFromError(error)) {
        handleGenericError(error);
      }
    },
    [recoverFromError]
  );

  return (
    <Stack ref={chatAreaRef} className="h-full min-h-0 w-full">
      <LeaveRunningChatGuard isRunning={isRunning} />
      {showBanner && (
        <Block padding="4" className="shrink-0">
          <NoHealthyDeploymentsBanner
            agentName={agentName}
            isDeploying={isDeploying}
            onDeploy={onDeploy}
            canDeploy={canDeploy}
            isAgentPending={isAgentPending}
            message={unavailableMessage}
          />
        </Block>
      )}
      {downServers?.length ? (
        <Block padding="4" className="shrink-0 pb-0">
          <Banner kind="inline" status="error" className="[overflow-wrap:anywhere]">
            {`MCP ${downServers.length === 1 ? 'server' : 'servers'} ${downServers.map(({ name }) => name).join(', ')} failed to start. The agent runs without ${downServers.length === 1 ? 'its' : 'their'} tools.`}
          </Banner>
        </Block>
      ) : null}
      <Block className="flex-1 min-h-0" padding="4">
        <ModelChat
          model={chatDeployment?.name ?? agentName ?? ''}
          workspace={workspace}
          baseURL={
            chatDeployment
              ? `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/${workspace}/deployments/${chatDeployment.name}/-/v1`
              : undefined
          }
          extraHeaders={extraHeaders}
          onError={handleChatError}
          onReset={resetSession}
          onRunningChange={setIsRunning}
          disabled={
            isDeploymentsLoading ||
            !chatDeployment ||
            isSessionPending ||
            Boolean(modelUnavailableMessage)
          }
          emptyState={chatEmptyState(showBanner ? unavailableMessage : modelUnavailableMessage)}
          unavailableReason={modelUnavailableMessage}
          describeError={describeChatError}
        />
      </Block>
    </Stack>
  );
};
