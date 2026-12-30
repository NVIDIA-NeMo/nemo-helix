// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KVPair } from '@nemo/common/src/components/KVPair';
import { MiddleTruncatedText } from '@nemo/common/src/components/MiddleTruncatedText';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import { Anchor, Stack, TextArea } from '@nvidia/foundations-react-core';
import { DetailPanel } from '@studio/components/DetailPanel';
import { EditableValue } from '@studio/routes/agents/AgentDetailRoute/overview/EditableValue';
import { useAgentModelRoutes } from '@studio/routes/agents/AgentDetailRoute/overview/useAgentModelRoutes';
import type { FC } from 'react';

interface AgentSummaryPanelProps {
  workspace: string;
  agent?: Agent;
  modelNames: string[];
}

/** At-a-glance identity for the agent, alongside the overview statistics. */
export const AgentSummaryPanel: FC<AgentSummaryPanelProps> = ({ workspace, agent, modelNames }) => {
  const modelRoutes = useAgentModelRoutes(workspace, modelNames);
  return (
    <DetailPanel key={`${workspace}/${agent?.name}`} title="Details">
      <Stack gap="3">
        {agent?.config_format && (
          <KVPair label="Type" value={agent.config_format} size="narrow" orientation="horizontal" />
        )}
        {agent?.project && (
          <KVPair label="Project" value={agent.project} size="narrow" orientation="horizontal" />
        )}
        <KVPair
          label={modelNames.length > 1 ? 'Models' : 'Model'}
          size="narrow"
          orientation="horizontal"
          attributes={{ value: { className: 'min-w-0 flex-1' } }}
          value={
            modelRoutes.length > 0 ? (
              <Stack gap="2" className="min-w-0">
                {modelRoutes.map(({ name, href }) =>
                  href ? (
                    <Anchor key={name} asChild>
                      <Link to={href} title={name} aria-label={name} className="block min-w-0">
                        <MiddleTruncatedText text={name} />
                      </Link>
                    </Anchor>
                  ) : (
                    <span key={name} title={name} className="block min-w-0">
                      <MiddleTruncatedText text={name} />
                    </span>
                  )
                )}
              </Stack>
            ) : null
          }
        />
        <KVPair
          label="Agent ID"
          value={agent?.id}
          size="narrow"
          orientation="horizontal"
          truncate
          loading={!agent}
        />
        <KVPair
          label="Description"
          value={
            agent?.name ? (
              <EditableValue
                workspace={workspace}
                agentName={agent.name}
                label="description"
                value={agent.description ?? ''}
                toRequest={(description) => ({ description })}
                renderEditor={(description, setDescription, disabled) => (
                  <TextArea
                    value={description}
                    onValueChange={setDescription}
                    disabled={disabled}
                    rows={4}
                    attributes={{ TextAreaElement: { 'aria-label': 'Description' } }}
                  />
                )}
              >
                {agent.description || '—'}
              </EditableValue>
            ) : null
          }
          size="narrow"
          orientation="horizontal"
          attributes={{ value: { className: 'min-w-0 flex-1' } }}
          loading={!agent}
        />
        <KVPair
          label="Created"
          size="narrow"
          orientation="horizontal"
          value={agent?.created_at ? <RelativeTime datetime={agent.created_at} /> : null}
          loading={!agent}
        />
        <KVPair
          label="Updated"
          size="narrow"
          orientation="horizontal"
          value={agent?.updated_at ? <RelativeTime datetime={agent.updated_at} /> : null}
          loading={!agent}
        />
      </Stack>
    </DetailPanel>
  );
};
