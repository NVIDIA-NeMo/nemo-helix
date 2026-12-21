// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import type { Root as DataViewRoot } from '@nemo/common/src/components/DataView/internal';
import {
  ROW_ACTIONS_COLUMN_SIZE,
  ROW_SELECTION_COLUMN_SIZE,
  StudioDataView,
} from '@nemo/common/src/components/DataView/StudioDataView';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { JOB_POLLING_INTERVAL_LONG } from '@nemo/common/src/constants';
import { useRowLinks } from '@nemo/common/src/hooks/useRowNavigation';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { type AgentConfig, getAgentModelNames } from '@nemo/common/src/utils/agents';
import { getSortParamWithWhitelist } from '@nemo/common/src/utils/query';
import { Trash } from '@nemo/icons/icons';
import {
  agentsListDeployments,
  getAgentsListDeploymentsQueryKey,
  useAgentsDeleteDeployment,
  useAgentsListDeployments,
} from '@nemo/sdk/generated/agents/agent-deployments';
import {
  getAgentsListAgentsQueryKey,
  useAgentsDeleteAgent,
  useAgentsListAgents,
} from '@nemo/sdk/generated/agents/agents';
import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { Button, Text } from '@nvidia/foundations-react-core';
import { AGENT_SOURCE_LABELS, type AgentSource, agentSource } from '@studio/api/agents/agentSource';
import { hasAgentConfig, NO_CONFIG_DEPLOY_MESSAGE } from '@studio/api/agents/hasAgentConfig';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getModelCompareRoute } from '@studio/routes/utils';
import { keepPreviousData, useQueryClient } from '@tanstack/react-query';
import { type ComponentProps, type FC, useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router';

export type { Agent, AgentDeployment };

const TERMINAL_DEPLOYMENT_STATUSES = new Set(['running', 'failed', 'stopped', 'error']);

export type AgentTableRow = {
  id: string;
  name: string;
  workspace: string;
  description?: string;
  config?: AgentConfig;
  config_format?: string;
  created_at?: string;
  models: string[];
  source?: AgentSource;
  deploymentsStatus: string;
  deploymentsDeploying: boolean;
};

const SORTABLE_FIELDS = ['name', 'created_at'] as const;
const DEFAULT_SORT = '-created_at';

type DeleteState =
  | { kind: 'agent'; item: AgentTableRow }
  | { kind: 'bulk'; items: AgentTableRow[] }
  | null;

export interface CombinedAgentsTableProps {
  /**
   * The page an agent's row opens. Clicking the row opens it (Cmd, Ctrl, or middle click opens a
   * new tab), and hovering or focusing the row starts loading its code.
   */
  getAgentRowHref?: (agent: AgentTableRow) => string | undefined;
  onCreateDeployment?: (agentName: string) => void;
  onCloneAgent?: (agent: AgentTableRow) => void;
  onAgentsLoaded?: (agents: Agent[]) => void;
  canTestModels?: boolean;
}

export const AgentsTable: FC<CombinedAgentsTableProps> = ({
  getAgentRowHref,
  onCreateDeployment,
  onCloneAgent,
  onAgentsLoaded,
  canTestModels = true,
}) => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const toast = useToast();
  const [deleteState, setDeleteState] = useState<DeleteState>(null);
  const rowLinks = useRowLinks((agent: AgentTableRow) => getAgentRowHref?.(agent));

  const dataViewState = useStudioDataViewState({
    defaultSort: [{ id: 'created_at', desc: true }],
  });

  // `keepPreviousData` keeps the previous workspace's rows on screen after a switch,
  // so a selection made there would still resolve — and delete by name against the new
  // workspace. Drop it as soon as the workspace changes.
  const clearRowSelection = dataViewState.rowSelection.set;
  useEffect(() => {
    clearRowSelection({});
  }, [workspace, clearRowSelection]);

  const page = dataViewState.pagination.state.pageIndex + 1;
  const pageSize = dataViewState.pagination.state.pageSize;
  const sortParam = getSortParamWithWhitelist(
    dataViewState.sorting.state,
    SORTABLE_FIELDS,
    DEFAULT_SORT
  );

  const {
    data: agentsResponse,
    isLoading: agentsLoading,
    error: agentsError,
  } = useAgentsListAgents(
    workspace,
    { page, page_size: pageSize, sort: sortParam },
    {
      query: {
        placeholderData: keepPreviousData,
        refetchInterval: JOB_POLLING_INTERVAL_LONG,
      },
    }
  );

  const { data: deploymentsResponse } = useAgentsListDeployments(workspace, undefined, {
    query: { refetchInterval: JOB_POLLING_INTERVAL_LONG },
  });

  const agentsData = agentsResponse?.data;

  useEffect(() => {
    if (agentsData) {
      onAgentsLoaded?.(agentsData);
    }
  }, [agentsData, onAgentsLoaded]);

  const totalCount = agentsResponse?.pagination?.total_results ?? agentsData?.length ?? 0;
  const deploymentsData = deploymentsResponse?.data;

  const tableData = useMemo<AgentTableRow[]>(() => {
    const deployments = deploymentsData ?? [];
    return (agentsData ?? []).map((agent) => {
      const agentDeployments = deployments.filter((d) => d.agent === agent.name);
      const total = agentDeployments.length;
      const healthy = agentDeployments.filter((d) => d.status === 'running').length;
      const deploymentsDeploying = agentDeployments.some(
        (d) => d.status && !TERMINAL_DEPLOYMENT_STATUSES.has(d.status) && d.status !== 'deleting'
      );
      const deploymentsStatus = total === 0 ? 'No Deployments' : `${healthy}/${total} Healthy`;
      const config = agent.config as AgentConfig | undefined;
      return {
        id: agent.id ?? agent.name ?? '',
        name: agent.name ?? '',
        workspace: agent.workspace,
        description: agent.description,
        config,
        config_format: agent.config_format,
        created_at: agent.created_at,
        models: getAgentModelNames(config),
        source: agentSource(agent),
        deploymentsStatus,
        deploymentsDeploying,
      };
    });
  }, [agentsData, deploymentsData]);

  const deleteAgentMutation = useAgentsDeleteAgent();
  const deleteDeploymentMutation = useAgentsDeleteDeployment();

  const refreshAfterDelete = () => {
    void queryClient.refetchQueries({ queryKey: getAgentsListAgentsQueryKey(workspace) });
    void queryClient.invalidateQueries({ queryKey: getAgentsListDeploymentsQueryKey(workspace) });
  };

  const fetchAgentDeploymentNames = async (agentName: string): Promise<string[]> => {
    const PAGE_SIZE = 100;
    const MAX_PAGES = 50;
    const names: string[] = [];
    for (let page = 1; page <= MAX_PAGES; page += 1) {
      const resp = await agentsListDeployments(workspace, { page, page_size: PAGE_SIZE });
      for (const d of resp.data ?? []) {
        if (d.agent === agentName && d.name) {
          names.push(d.name);
        }
      }
      if (page >= (resp.pagination?.total_pages ?? 1)) {
        break;
      }
    }
    return names;
  };

  const deleteAgentWithDeployments = async (agentName: string): Promise<void> => {
    const deploymentNames = await fetchAgentDeploymentNames(agentName);
    await Promise.all(
      deploymentNames.map((name) =>
        deleteDeploymentMutation.mutateAsync({ workspace, name }).catch((err) => {
          // A deployment already gone (404) is fine; anything else aborts this agent.
          if ((err as { response?: { status?: number } })?.response?.status === 404) {
            return;
          }
          throw err;
        })
      )
    );
    await deleteAgentMutation.mutateAsync({ workspace, name: agentName });
  };

  const handleDelete = async (): Promise<boolean> => {
    if (!deleteState) {
      return false;
    }
    const agents = deleteState.kind === 'agent' ? [deleteState.item] : deleteState.items;
    const results = await Promise.allSettled(agents.map((a) => deleteAgentWithDeployments(a.name)));
    const failed = results.filter((r) => r.status === 'rejected').length;

    refreshAfterDelete();
    if (failed < agents.length) {
      dataViewState.rowSelection.set({});
    }

    if (failed > 0) {
      toast.error(
        agents.length === 1
          ? 'Failed to delete agent.'
          : `Failed to delete ${failed} of ${agents.length} agents.`
      );
      return false;
    }
    toast.success(agents.length === 1 ? 'Agent deleted.' : `${agents.length} agents deleted.`);
    return true;
  };

  const makeColumns = useCallback<
    ComponentProps<typeof DataViewRoot<AgentTableRow>>['makeColumns']
  >(
    ({ accessor }, { rowActionsColumn, rowSelectionColumn }) => [
      rowSelectionColumn({ size: ROW_SELECTION_COLUMN_SIZE }),
      accessor('name', {
        header: 'Name',
        enableSorting: true,
      }),
      accessor('description', {
        header: 'Description',
        enableSorting: false,
        cell: ({ row }) => <Text>{row.original.description || '-'}</Text>,
      }),
      accessor('source', {
        header: 'Type',
        enableSorting: false,
        cell: ({ row }) => (
          <Text>{row.original.source ? AGENT_SOURCE_LABELS[row.original.source] : '-'}</Text>
        ),
      }),
      accessor('models', {
        header: 'Model',
        enableSorting: false,
        cell: ({ row }) => <Text>{row.original.models.join(', ') || '-'}</Text>,
      }),
      accessor('deploymentsStatus', {
        header: 'Deployments',
        enableSorting: false,
        cell: ({ row }) =>
          row.original.deploymentsDeploying ? (
            <Text>Deploying...</Text>
          ) : (
            <Text>{row.original.deploymentsStatus}</Text>
          ),
      }),
      accessor('created_at', {
        header: 'Created',
        size: 200,
        enableSorting: true,
        cell: ({ row }) =>
          row.original.created_at ? (
            <RelativeTime datetime={row.original.created_at} />
          ) : (
            <Text>-</Text>
          ),
      }),
      rowActionsColumn({
        size: ROW_ACTIONS_COLUMN_SIZE,
        enableResizing: false,
        cell: ({ row: { original: row } }) => (
          <QuickActionsMenuRoot
            actions={[
              {
                label: 'Deploy',
                disabled: !hasAgentConfig(row.config),
                disabledReason: NO_CONFIG_DEPLOY_MESSAGE,
                onSelect: () => onCreateDeployment?.(row.name),
              },
              ...(canTestModels
                ? [
                    {
                      label: 'Test models',
                      onSelect: () => {
                        const target = getModelCompareRoute(workspace);
                        const model = row.models[0];
                        const urn = model ? `${row.workspace}/${model}` : null;
                        navigate(urn ? `${target}?model=${encodeURIComponent(urn)}` : target);
                      },
                    },
                  ]
                : []),
              { label: 'Clone', onSelect: () => onCloneAgent?.(row) },
            ]}
            deleteAction={{ onSelect: () => setDeleteState({ kind: 'agent', item: row }) }}
          />
        ),
      }),
    ],
    [canTestModels, navigate, onCloneAgent, onCreateDeployment, workspace]
  );

  return (
    <>
      <StudioDataView
        dataViewState={dataViewState}
        makeColumns={makeColumns}
        renderBulkActions={({ selectedRows }) => (
          <Button
            kind="tertiary"
            aria-label="Delete selected agents"
            onClick={() => setDeleteState({ kind: 'bulk', items: selectedRows })}
          >
            <Trash /> Delete
          </Button>
        )}
        {...rowLinks}
        attributes={{
          DataViewRoot: {
            data: tableData,
            totalCount,
            requestStatus: agentsError
              ? 'error'
              : agentsLoading && !agentsData
                ? 'loading'
                : undefined,
          },
          DataViewTableContent: {
            renderEmptyState: ({ hasFiltersApplied, hasSearchApplied }) =>
              hasFiltersApplied || hasSearchApplied ? (
                <EntityEmptyState
                  entity="agents"
                  variant="no-results"
                  onClearFilters={dataViewState.resetFilters}
                />
              ) : (
                <EntityEmptyState entity="agents" variant="first-use" />
              ),
            renderErrorState: () => (
              <ErrorPanel
                errorMessage={getErrorMessage(agentsError ?? new Error('Failed to load agents.'))}
              />
            ),
          },
        }}
      />
      {deleteState && (
        <DeleteConfirmationModal
          open
          entity="agent"
          ids={
            deleteState.kind === 'bulk'
              ? deleteState.items.map((agent) => agent.name)
              : [deleteState.item.name]
          }
          description={
            deleteState.kind === 'bulk' && deleteState.items.length > 1
              ? "The agents and all of their deployments are deleted and can't be restored."
              : "The agent and all of its deployments are deleted and can't be restored."
          }
          onDelete={handleDelete}
          onClose={() => setDeleteState(null)}
          suppressResultToasts
        />
      )}
    </>
  );
};
