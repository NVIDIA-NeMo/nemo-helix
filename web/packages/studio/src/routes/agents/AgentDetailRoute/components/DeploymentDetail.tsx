// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ExpandableMessage } from '@nemo/common/src/components/ExpandableMessage';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { JOB_POLLING_INTERVAL_MS } from '@nemo/common/src/constants';
import { useAgentsGetDeployment } from '@nemo/sdk/generated/agents/agent-deployments';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import {
  Banner,
  Block,
  Button,
  Flex,
  KeyValueGroup,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import type { AgentSpecSource } from '@studio/api/agents/useAgentSpecFileset';
import { CommitLink } from '@studio/routes/agents/AgentDetailRoute/components/CommitLink';
import { DeploymentLogsView } from '@studio/routes/agents/AgentDetailRoute/DeploymentLogsView';
import { deploymentModeLabel, deploymentUrl } from '@studio/routes/agents/AgentDetailRoute/helpers';
import type { FC } from 'react';

interface DeploymentDetailProps {
  workspace: string;
  deployment: AgentDeployment;
  specSource?: AgentSpecSource;
  onChat: (deployment: AgentDeployment) => void;
  onDelete: (deployment: AgentDeployment) => void;
}

export const DeploymentDetail: FC<DeploymentDetailProps> = ({
  workspace,
  deployment,
  specSource,
  onChat,
  onDelete,
}) => {
  const { name = '', status, image, spec_revision: revision } = deployment;
  const url = deploymentUrl(deployment);
  const isDeleting = status === 'deleting';
  const hasServerMessage = isDeleting || status === 'failed';
  const { data: detail } = useAgentsGetDeployment(workspace, name, {
    query: {
      enabled: !!name && hasServerMessage,
      refetchInterval: isDeleting ? JOB_POLLING_INTERVAL_MS : false,
    },
  });
  const message = (hasServerMessage && detail?.error) || deployment.error;

  const metadata = [
    { slotLabel: 'Runtime', slotValue: deploymentModeLabel(deployment.deployment_mode) },
    ...(url
      ? [{ slotLabel: 'Endpoint', slotValue: <span className="break-all">{url}</span> }]
      : []),
    ...(image
      ? [{ slotLabel: 'Image', slotValue: <span className="break-all font-mono">{image}</span> }]
      : []),
    ...(revision
      ? [
          {
            slotLabel: 'Commit',
            slotValue: (
              <span>
                <CommitLink source={specSource} revision={revision} />
                {specSource && revision !== specSource.revision ? (
                  <>
                    {' · source is now '}
                    <CommitLink source={specSource} revision={specSource.revision} />
                  </>
                ) : null}
              </span>
            ),
          },
        ]
      : []),
  ];

  return (
    <Stack gap="4" className="h-full min-h-0 overflow-y-auto p-4">
      <Flex align="center" justify="between" gap="2" wrap="wrap" className="shrink-0">
        <Flex align="center" gap="2" className="min-w-0">
          <Text kind="body/bold/md" className="truncate" title={name}>
            {name}
          </Text>
          <StatusBadge status={status} />
        </Flex>
        <Flex align="center" gap="1">
          <Button
            kind="tertiary"
            size="small"
            disabled={status !== 'running'}
            onClick={() => onChat(deployment)}
          >
            Chat
          </Button>
          <Button kind="tertiary" size="small" color="danger" onClick={() => onDelete(deployment)}>
            Delete
          </Button>
        </Flex>
      </Flex>
      <KeyValueGroup className="shrink-0" items={metadata} />
      {message ? (
        <Banner kind="inline" status={isDeleting ? 'warning' : 'error'} className="shrink-0">
          <ExpandableMessage
            key={name}
            message={message}
            characterLimit={150}
            attributes={{
              Text: { kind: 'body/regular/sm', className: 'whitespace-pre-wrap break-words' },
            }}
          />
        </Banner>
      ) : null}
      <Block className="min-h-80 w-full flex-1">
        <DeploymentLogsView
          key={name}
          workspace={workspace}
          deploymentName={name}
          status={status}
        />
      </Block>
    </Stack>
  );
};
