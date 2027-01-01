// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KVPair } from '@nemo/common/src/components/KVPair';
import { MiddleTruncatedText } from '@nemo/common/src/components/MiddleTruncatedText';
import { WorkspaceModelSelect } from '@nemo/common/src/components/ModelSelectV2/WorkspaceModelSelect';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { hasModelProvider } from '@nemo/common/src/utils/models';
import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import { Anchor, Stack, TextArea } from '@nvidia/foundations-react-core';
import { DetailPanel } from '@studio/components/DetailPanel';
import { stripWorkspacePrefix } from '@studio/routes/agents/AgentDetailRoute/overview/agentModelRoute';
import { EditableValue } from '@studio/routes/agents/AgentDetailRoute/overview/EditableValue';
import { replaceAgentModel } from '@studio/routes/agents/AgentDetailRoute/overview/replaceAgentModel';
import { useAgentModelRoutes } from '@studio/routes/agents/AgentDetailRoute/overview/useAgentModelRoutes';
import { type FC, Fragment } from 'react';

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
                {modelRoutes.map(({ name, href }) => {
                  const shortName = stripWorkspacePrefix(name, workspace);
                  const display = href ? (
                    <Anchor asChild>
                      <Link to={href} title={name} aria-label={shortName} className="block min-w-0">
                        <MiddleTruncatedText text={shortName} />
                      </Link>
                    </Anchor>
                  ) : (
                    <span title={name} className="block min-w-0">
                      <MiddleTruncatedText text={shortName} />
                    </span>
                  );
                  if (!agent?.name || agent.plugin_managed_agent) {
                    return <Fragment key={name}>{display}</Fragment>;
                  }
                  return (
                    <EditableValue
                      key={name}
                      workspace={workspace}
                      agentName={agent.name}
                      label={modelRoutes.length > 1 ? `model ${name}` : 'model'}
                      value={name}
                      toRequest={(model) => ({
                        config: replaceAgentModel(agent.config, name, model),
                      })}
                      renderEditor={(model, setModel, disabled) => (
                        <WorkspaceModelSelect
                          workspace={workspace}
                          include={hasModelProvider}
                          value={{ model: model.includes('/') ? model : `${workspace}/${model}` }}
                          onValueChange={(selection) =>
                            setModel(stripWorkspacePrefix(selection.model, workspace))
                          }
                          disabled={disabled}
                          hideAdapters
                          fullWidth
                          aria-label="Model"
                        />
                      )}
                    >
                      {display}
                    </EditableValue>
                  );
                })}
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
