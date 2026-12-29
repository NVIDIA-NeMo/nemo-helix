// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KVPair } from '@nemo/common/src/components/KVPair';
import { MiddleTruncatedText } from '@nemo/common/src/components/MiddleTruncatedText';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import { Anchor, Stack, Text } from '@nvidia/foundations-react-core';
import { useAgentFileset } from '@studio/api/agents/useAgentFileset';
import { agentSpecSource } from '@studio/api/agents/useAgentSpecFileset';
import { shortRevision } from '@studio/routes/agents/AgentDetailRoute/helpers';
import { getFilesetDetailRoute } from '@studio/routes/utils';
import type { FC } from 'react';

interface AgentFilesetRowProps {
  workspace: string;
  agent?: Agent;
}

export const AgentFilesetRow: FC<AgentFilesetRowProps> = ({ workspace, agent }) => {
  const { ref, fileset, isPending, isMissing } = useAgentFileset(workspace, agent);
  const source = agentSpecSource(fileset);

  const renderValue = () => {
    if (!ref) {
      return null;
    }
    const label = ref.workspace === workspace ? ref.name : `${ref.workspace}/${ref.name}`;
    if (isMissing) {
      return agent?.reference?.fileset ? `${label} (not found)` : null;
    }
    return (
      <Stack gap="1" className="min-w-0">
        <Anchor asChild>
          <Link
            to={getFilesetDetailRoute(ref.workspace, ref.name)}
            title={label}
            aria-label={label}
            className="block min-w-0"
          >
            <MiddleTruncatedText text={label} />
          </Link>
        </Anchor>
        {source && (
          <Text kind="body/regular/sm" className="text-secondary">
            {source.trackedRevision
              ? `Tracking ${source.trackedRevision} at ${shortRevision(source.revision)}`
              : `Pinned to ${shortRevision(source.revision)}`}
          </Text>
        )}
      </Stack>
    );
  };

  return (
    <KVPair
      label="Fileset"
      size="narrow"
      orientation="horizontal"
      attributes={{ value: { className: 'min-w-0 flex-1' } }}
      value={renderValue()}
      loading={isPending}
    />
  );
};
