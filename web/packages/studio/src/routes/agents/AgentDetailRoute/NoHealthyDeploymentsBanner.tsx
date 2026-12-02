// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CircleTick } from '@nemo/icons/icons';
import { Banner, Button, Flex, Text } from '@nvidia/foundations-react-core';
import { NO_CONFIG_DEPLOY_MESSAGE } from '@studio/api/agents/hasAgentConfig';
import type { FC } from 'react';

export const NO_HEALTHY_DEPLOYMENTS_MESSAGE = 'No healthy deployments available to chat with.';

interface NoHealthyDeploymentsBannerProps {
  agentName?: string;
  isDeploying: boolean;
  onDeploy: () => void;
  message?: string;
  canDeploy: boolean;
  /** Until the agent loads, `canDeploy` is false for every agent, so it cannot be trusted yet. */
  isAgentPending?: boolean;
}

export const NoHealthyDeploymentsBanner: FC<NoHealthyDeploymentsBannerProps> = ({
  agentName,
  isDeploying,
  onDeploy,
  canDeploy,
  isAgentPending,
  message = NO_HEALTHY_DEPLOYMENTS_MESSAGE,
}) => (
  <Banner
    kind="inline"
    status="warning"
    slotActions={
      isDeploying ? (
        <Flex align="center" className="h-full" gap="2">
          <CircleTick size="14" className="animate-spin" aria-label="Deploying agent" />
          <Text kind="label/regular/sm">Deploying…</Text>
        </Flex>
      ) : (
        <Button
          kind="secondary"
          size="small"
          disabled={!agentName || isAgentPending}
          onClick={onDeploy}
        >
          {canDeploy || isAgentPending ? 'Deploy this Agent' : 'Upload'}
        </Button>
      )
    }
  >
    {canDeploy || isAgentPending ? message : `${message} ${NO_CONFIG_DEPLOY_MESSAGE}`}
  </Banner>
);
