// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { IconError } from '@nemo/icons/icons';
import { Button, PageHeader, Stack, Text } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { AgentsTable, type AgentTableRow } from '@studio/components/dataViews/AgentsDataView';
import { ROUTES } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import {
  usePluginInstalled,
  usePluginsError,
  usePluginsLoaded,
} from '@studio/plugins/PluginContext';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { CloneAgentModal } from '@studio/routes/agents/AgentsListRoute/CloneAgentModal';
import { CreateDeploymentModal } from '@studio/routes/agents/AgentsListRoute/CreateDeploymentModal';
import { NewAgentModal } from '@studio/routes/agents/AgentsListRoute/NewAgentModal';
import { isNewAgentTab } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/const';
import type { NewAgentTab } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/type';
import { QUERY_PARAMETERS } from '@studio/routes/constants';
import { getAgentDetailRoute, getAgentsListRoute } from '@studio/routes/utils';
import { type FC, useState } from 'react';
import { generatePath, Navigate, useNavigate, useSearchParams } from 'react-router';

interface AgentsListRouteProps {
  isNew?: boolean;
}

export const AgentsListRoute: FC<AgentsListRouteProps> = ({ isNew = false }) => {
  const pluginsLoaded = usePluginsLoaded();
  const pluginsError = usePluginsError();
  const agentsInstalled = usePluginInstalled('agents');
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [createDeploymentAgent, setCreateDeploymentAgent] = useState<string | null>(null);
  const [newAgentTab, setNewAgentTab] = useState<NewAgentTab | null>(null);
  const [cloneSource, setCloneSource] = useState<AgentTableRow | null>(null);

  const method = searchParams.get(QUERY_PARAMETERS.method);
  const methodFromUrl = isNewAgentTab(method) ? method : 'upload';
  const legacyMethod = searchParams.get(QUERY_PARAMETERS.register);
  const closeNewAgent = () => {
    setNewAgentTab(null);
    if (isNew) {
      const rest = new URLSearchParams(searchParams);
      rest.delete(QUERY_PARAMETERS.method);
      navigate(
        { pathname: getAgentsListRoute(workspace), search: rest.toString() },
        { replace: true }
      );
    }
  };

  useBreadcrumbs({
    items: [{ slotLabel: 'Agents' }],
  });

  usePageCommands([
    {
      id: 'create',
      title: 'Register agent',
      keywords: ['new', 'create', 'upload', 'add'],
      shortcut: CREATE_SHORTCUT,
      // Mirrors the early returns below: only offered when the page renders its button.
      enabled: (pluginsLoaded || !!pluginsError) && (!!pluginsError || agentsInstalled),
      perform: () => setNewAgentTab('upload'),
    },
  ]);

  const agentHref = (agent: AgentTableRow) => getAgentDetailRoute(workspace, agent.name);

  if (!isNew && isNewAgentTab(legacyMethod)) {
    const params = new URLSearchParams(searchParams);
    params.delete(QUERY_PARAMETERS.register);
    params.set(QUERY_PARAMETERS.method, legacyMethod);
    return (
      <Navigate
        to={{
          pathname: generatePath(ROUTES.workspace.agentsNew, { workspace }),
          search: params.toString(),
        }}
        replace
      />
    );
  }

  if (!pluginsLoaded && !pluginsError) {
    return null;
  }

  if (pluginsLoaded && !pluginsError && !agentsInstalled) {
    return (
      <Stack className="h-full justify-center mx-auto max-w-[640px]" gap="density-md">
        <IconError className="size-16 stroke-2" color="var(--text-color-feedback-danger)" />
        <Text kind="display/xl">Plugin Not Enabled</Text>
        <Text kind="title/lg">The Agents plugin is not installed.</Text>
        <Text lineHeight="150">
          To use this page, the <strong>agents</strong> plugin must be registered with the platform.
          Ask your administrator to install and enable the agents plugin.
        </Text>
      </Stack>
    );
  }

  return (
    <AccessibleTitle title={`Agents for ${workspace}`}>
      <Stack className="h-full" gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0"
          slotHeading="Agents"
          slotDescription="View and manage AI agents and their deployments."
          slotActions={
            <Button color="brand" onClick={() => setNewAgentTab('upload')}>
              Register Agent
            </Button>
          }
        />
        <AgentsTable
          getAgentRowHref={agentHref}
          onCreateDeployment={(agentName) => setCreateDeploymentAgent(agentName)}
          onCloneAgent={setCloneSource}
        />
      </Stack>
      <NewAgentModal
        open={isNew || newAgentTab !== null}
        onClose={closeNewAgent}
        workspace={workspace}
        initialTab={newAgentTab ?? methodFromUrl}
      />
      <CloneAgentModal
        open={cloneSource !== null}
        onClose={() => setCloneSource(null)}
        workspace={workspace}
        sourceAgent={cloneSource}
      />
      <CreateDeploymentModal
        open={createDeploymentAgent !== null}
        agent={createDeploymentAgent || undefined}
        onClose={() => setCreateDeploymentAgent(null)}
        workspace={workspace}
      />
    </AccessibleTitle>
  );
};
