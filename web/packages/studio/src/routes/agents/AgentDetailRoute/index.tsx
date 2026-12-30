// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { getAgentModelNames } from '@nemo/common/src/utils/agents';
import { Cog, Commit, CopyDoc } from '@nemo/icons/icons';
import type { OptimizationStrategy } from '@nemo/sdk/generated/agent-optimization/schema/OptimizationStrategy';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { Badge, Block, Button, Flex, Stack, TabsContent } from '@nvidia/foundations-react-core';
import { hasAgentConfig } from '@studio/api/agents/hasAgentConfig';
import { agentSpecSource, useAgentSpecFileset } from '@studio/api/agents/useAgentSpecFileset';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ImportTracesModal } from '@studio/components/ImportTracesModal';
import { DetailPageLayout } from '@studio/components/Layouts/DetailPageLayout';
import {
  AGENT_CONTAINER_DEPLOYMENTS_ENABLED,
  AGENT_OPTIMIZATION_FORM_ENABLED,
  AGENT_OPTIMIZATIONS_ENABLED,
  INTAKE_ENABLED,
  OPTIMIZER_ENABLED,
} from '@studio/constants/environment';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { AgentConfigPanel } from '@studio/routes/agents/AgentDetailRoute/AgentConfigPanel';
import { AgentDetailCTAs } from '@studio/routes/agents/AgentDetailRoute/AgentDetailCTAs';
import { AgentRuntimePanel } from '@studio/routes/agents/AgentDetailRoute/AgentRuntimePanel';
import { AgentToolsPanel } from '@studio/routes/agents/AgentDetailRoute/AgentToolsPanel';
import { InsightsHeaderActions } from '@studio/routes/agents/AgentDetailRoute/analysis/InsightsHeaderActions';
import {
  BuildThenDeploy,
  type PendingImageBuild,
} from '@studio/routes/agents/AgentDetailRoute/BuildThenDeploy';
import { ChatPlaygroundContent } from '@studio/routes/agents/AgentDetailRoute/ChatPlaygroundContent';
import { DeploymentLogsView } from '@studio/routes/agents/AgentDetailRoute/DeploymentLogsView';
import { DeploymentsTab } from '@studio/routes/agents/AgentDetailRoute/DeploymentsTab';
import { EvaluationsTab } from '@studio/routes/agents/AgentDetailRoute/EvaluationsTab';
import { HeaderDeploymentSelect } from '@studio/routes/agents/AgentDetailRoute/HeaderDeploymentSelect';
import { shortRevision } from '@studio/routes/agents/AgentDetailRoute/helpers';
import { InsightsTab } from '@studio/routes/agents/AgentDetailRoute/InsightsTab';
import { LaunchOptimizeModal } from '@studio/routes/agents/AgentDetailRoute/optimizations/LaunchOptimizeModal';
import { OptimizationsTab } from '@studio/routes/agents/AgentDetailRoute/optimizations/OptimizationsTab';
import { OverviewTab } from '@studio/routes/agents/AgentDetailRoute/OverviewTab';
import {
  ACTION_SEARCH_PARAM,
  AGENT_DETAIL_TABS,
  type AgentDetailTab,
  DEFAULT_TAB,
  EVAL_TABS,
  isAgentDetailTab,
  isOptimizationView,
  OptimizationView,
  TAB_SEARCH_PARAM,
  VIEW_SEARCH_PARAM,
} from '@studio/routes/agents/AgentDetailRoute/tabs';
import { RequiresAgentSource } from '@studio/routes/agents/AgentDetailRoute/tracesOnly/RequiresAgentSource';
import { TracesTab } from '@studio/routes/agents/AgentDetailRoute/TracesTab';
import { useAgentDetails } from '@studio/routes/agents/AgentDetailRoute/useAgentDetails';
import { deriveWalkthroughStep } from '@studio/routes/agents/AgentDetailRoute/walkthrough';
import { WalkthroughCoachmarks } from '@studio/routes/agents/AgentDetailRoute/WalkthroughCoachmarks';
import {
  clearAgentWalkthroughPending,
  isAgentWalkthroughPending,
} from '@studio/routes/agents/AgentDetailRoute/walkthroughStorage';
import { CreateDeploymentModal } from '@studio/routes/agents/AgentsListRoute/CreateDeploymentModal';
import { NewAgentModal } from '@studio/routes/agents/AgentsListRoute/NewAgentModal';
import { getAgentRunEvaluationRoute, getAgentsListRoute } from '@studio/routes/utils';
import { type FC, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router';

export const AgentDetailRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const { [ROUTE_PARAMS.agentName]: agentName } = useParams<{ agentName: string }>();
  const [searchParams, setSearchParams] = useSearchParams();
  const [selectedDeploymentName, setSelectedDeploymentName] = useState<string | undefined>();
  const [createDeploymentOpen, setCreateDeploymentOpen] = useState(false);
  const [uploadOpen, setUploadOpen] = useState(false);
  const [importTracesOpen, setImportTracesOpen] = useState(false);
  const [configOpen, setConfigOpen] = useState(false);
  const [launchOptimizeOpen, setLaunchOptimizeOpen] = useState(false);
  const [launchStrategy, setLaunchStrategy] = useState<OptimizationStrategy | undefined>();
  const [deleteDeploymentTarget, setDeleteDeploymentTarget] = useState<AgentDeployment | null>(
    null
  );
  const deleteDeploymentName = deleteDeploymentTarget?.name;
  const { success, error } = useToast();
  const chatAreaRef = useRef<HTMLDivElement>(null);
  const deployButtonRef = useRef<HTMLDivElement>(null);
  const tabsRef = useRef<HTMLDivElement>(null);
  const [walkthroughActive, setWalkthroughActive] = useState(false);
  const [walkthroughDismissed, setWalkthroughDismissed] = useState(false);
  const tabFromUrl = searchParams.get(TAB_SEARCH_PARAM);
  const selectedTab: AgentDetailTab = isAgentDetailTab(tabFromUrl) ? tabFromUrl : DEFAULT_TAB;
  const viewFromUrl = searchParams.get(VIEW_SEARCH_PARAM);
  // Without the form flag there is nothing to create in the tab, so it only ever shows the table.
  const optimizationView: OptimizationView =
    AGENT_OPTIMIZATION_FORM_ENABLED && isOptimizationView(viewFromUrl)
      ? viewFromUrl
      : OptimizationView.Table;
  const isCreatingOptimization =
    selectedTab === 'optimizations' && optimizationView !== OptimizationView.Table;

  const {
    agent,
    isAgentPending,
    agentDeployments,
    agentEvals,
    isAgentEvalsPending,
    agentJobs,
    selectedDeployment,
    deleteDeploymentMutation,
    healthyDeployments,
    isDeploying,
    isDeploymentsLoading,
    refetchDeployments,
  } = useAgentDetails({
    workspace,
    agentName,
    selectedDeploymentName,
    evalsEnabled: EVAL_TABS.has(selectedTab),
  });
  const { data: specFileset } = useAgentSpecFileset(workspace, agentName);
  const specSource = agentSpecSource(specFileset);

  useEffect(() => {
    if (selectedTab === 'chat' && agentName) {
      void refetchDeployments({ cancelRefetch: false });
    }
  }, [selectedTab, agentName, refetchDeployments]);

  useBreadcrumbs({
    items: [
      { slotLabel: 'Agents', href: getAgentsListRoute(workspace) },
      { slotLabel: agentName ?? 'Agent details' },
    ],
  });

  useEffect(() => {
    setWalkthroughDismissed(false);
    setWalkthroughActive(!!agentName && isAgentWalkthroughPending(agentName));
  }, [agentName]);

  const walkthroughStep = deriveWalkthroughStep({
    active: walkthroughActive,
    dismissed: walkthroughDismissed,
    createDeploymentOpen,
    selectedTab,
    hasDeployment: agentDeployments.length > 0,
    hasHealthyDeployment: healthyDeployments.length > 0,
  });

  const endWalkthrough = () => {
    setWalkthroughDismissed(true);
    if (agentName) {
      clearAgentWalkthroughPending(agentName);
    }
  };

  const setSelectedTab = (tab: AgentDetailTab) => {
    setSearchParams({ [TAB_SEARCH_PARAM]: tab }, { replace: true });
  };

  const setOptimizationView = (view: OptimizationView) => {
    const params = new URLSearchParams({ [TAB_SEARCH_PARAM]: 'optimizations' });
    if (view !== OptimizationView.Table) {
      params.set(VIEW_SEARCH_PARAM, view);
    }
    setSearchParams(params);
  };

  // The in-tab flow is still behind its own flag; until it ships, Optimize opens the launch modal.
  const openOptimize = () =>
    AGENT_OPTIMIZATION_FORM_ENABLED
      ? setOptimizationView(OptimizationView.Strategy)
      : setLaunchOptimizeOpen(true);

  const switchToChat = (deployment: AgentDeployment) => {
    setSelectedDeploymentName(deployment.name);
    setSelectedTab('chat');
  };

  const viewLogs = (deployment: AgentDeployment) => {
    setSelectedDeploymentName(deployment.name);
    setSelectedTab('logs');
  };

  const modelNames = useMemo(() => getAgentModelNames(agent?.config), [agent?.config]);
  const canDeploy = hasAgentConfig(agent?.config);
  const isTracesOnly = !!agent && !canDeploy;
  const completeRegistration = () => setUploadOpen(true);
  // An agent with no config has nothing to deploy; the same buttons upload one instead.
  const onDeploy = () => (canDeploy ? setCreateDeploymentOpen(true) : completeRegistration());
  // Scoped to the agent: the route is reused across agents.
  const [pendingBuild, setPendingBuild] = useState<
    { agent: string; build: PendingImageBuild } | undefined
  >();
  const pendingBuildForAgent = pendingBuild?.agent === agentName ? pendingBuild?.build : undefined;
  const [buildError, setBuildError] = useState<{ agent: string; message: string } | undefined>();
  const buildErrorForAgent = buildError?.agent === agentName ? buildError?.message : undefined;
  const reportPendingBuild = useCallback(
    (build: PendingImageBuild | null) => {
      setPendingBuild(build && agentName ? { agent: agentName, build } : undefined);
      if (build) {
        setBuildError(undefined);
      }
    },
    [agentName]
  );
  const reportBuildError = useCallback(
    (message: string) => {
      if (agentName) {
        setBuildError({ agent: agentName, message });
      }
    },
    [agentName]
  );

  const canRunEvaluation = !!agentName && canDeploy;
  const navigate = useNavigate();
  const runEvaluation = () => {
    if (agentName) {
      navigate(getAgentRunEvaluationRoute(workspace, agentName));
    }
  };

  const actionFromUrl = searchParams.get(ACTION_SEARCH_PARAM);
  // Waits for the agent query to settle so the modal is gated on a real agent, then strips the
  // param either way: a link that cannot open its modal still lands on its tab. `isPending`, not
  // `isLoading`: a paused retry (hidden tab, offline) is not loading, but has not settled either.
  useEffect(() => {
    if (!actionFromUrl || isAgentPending) {
      return;
    }
    if (actionFromUrl === 'run-evaluation' && canRunEvaluation && agentName) {
      navigate(getAgentRunEvaluationRoute(workspace, agentName), { replace: true });
      return;
    }
    const optimizeRequested =
      actionFromUrl === 'optimize' && AGENT_OPTIMIZATIONS_ENABLED && !!agent && !isTracesOnly;
    if (optimizeRequested && !AGENT_OPTIMIZATION_FORM_ENABLED) {
      setLaunchOptimizeOpen(true);
    }
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.delete(ACTION_SEARCH_PARAM);
        if (optimizeRequested && AGENT_OPTIMIZATION_FORM_ENABLED) {
          next.set(TAB_SEARCH_PARAM, 'optimizations');
          next.set(VIEW_SEARCH_PARAM, 'strategy');
        }
        return next;
      },
      { replace: true }
    );
  }, [
    actionFromUrl,
    isAgentPending,
    agent,
    setSearchParams,
    canRunEvaluation,
    agentName,
    workspace,
    navigate,
    isTracesOnly,
  ]);

  const displayName = agent?.name ?? agentName ?? 'Agent details';

  const copyAgentId = async () => {
    if (!agent?.id) {
      return;
    }
    try {
      await navigator.clipboard.writeText(agent.id);
      success('Copied agent ID', { durationMs: 3000 });
    } catch {
      error('Error copying agent ID', { durationMs: 3000 });
    }
  };

  // Same gates as the header buttons, so the palette never offers what the page would refuse.
  usePageCommands([
    {
      id: 'agent.deploy',
      title: canDeploy ? 'Deploy agent' : 'Upload agent config',
      keywords: ['deployment', 'run'],
      enabled: !!agentName && !isDeploying && !isAgentPending,
      perform: onDeploy,
    },
    {
      id: 'agent.run-evaluation',
      title: 'Run evaluation',
      keywords: ['evaluate', 'eval', 'benchmark'],
      enabled: canRunEvaluation,
      perform: runEvaluation,
    },
    {
      id: 'agent.optimize',
      title: 'Optimize agent',
      keywords: ['optimization', 'tune'],
      // The deep link's gate plus the button's, so a traces-only agent is never offered it.
      enabled: AGENT_OPTIMIZATIONS_ENABLED && canDeploy && !isCreatingOptimization,
      perform: openOptimize,
    },
    {
      id: 'agent.import-traces',
      title: 'Import traces',
      keywords: ['telemetry', 'upload'],
      enabled: INTAKE_ENABLED && !!agentName,
      perform: () => setImportTracesOpen(true),
    },
    {
      id: 'agent.config',
      title: 'Open agent config',
      keywords: ['settings', 'configuration', 'yaml'],
      perform: () => setConfigOpen(true),
    },
    {
      id: 'agent.copy-id',
      title: 'Copy agent ID',
      keywords: ['clipboard'],
      enabled: !!agent?.id,
      perform: () => void copyAgentId(),
    },
  ]);

  return (
    <AccessibleTitle title={`${agentName ?? 'Agent'} details for ${workspace}`}>
      <DetailPageLayout
        title={displayName}
        slotBadges={
          <>
            {isTracesOnly ? null : (
              <HeaderDeploymentSelect
                deployments={agentDeployments}
                selected={selectedDeployment}
                canCreate={!!agentName && !isDeploying && !isAgentPending}
                onSelect={(name) => {
                  setSelectedDeploymentName(name);
                  setSearchParams(
                    (prev) => {
                      prev.delete('page');
                      return prev;
                    },
                    { replace: true }
                  );
                }}
                onCreate={onDeploy}
              />
            )}
            {agent?.id ? (
              <button
                type="button"
                className="group contents"
                onClick={copyAgentId}
                aria-label={`Copy agent ID ${agent.id}`}
              >
                <Badge kind="solid" color="gray" className="cursor-pointer">
                  <CopyDoc size="12" aria-hidden />
                  ID
                  <span className="max-w-0 overflow-hidden whitespace-nowrap transition-[max-width] duration-200 group-hover:max-w-96 group-focus-visible:max-w-96">
                    {agent.id}
                  </span>
                </Badge>
              </button>
            ) : null}
            {specSource ? (
              <Badge
                kind="solid"
                color="gray"
                aria-label={`Source: ${specSource.repository} at ${specSource.revision}`}
              >
                <Commit size="12" aria-hidden />
                {shortRevision(specSource.revision)}
              </Badge>
            ) : null}
          </>
        }
        tabs={AGENT_DETAIL_TABS}
        selectedTab={selectedTab}
        onTabChange={setSelectedTab}
        tabsListRef={tabsRef}
        slotActions={
          <>
            <Button
              kind="secondary"
              aria-label="Agent config"
              aria-haspopup="dialog"
              onClick={() => setConfigOpen(true)}
            >
              <Cog aria-hidden />
            </Button>
            {OPTIMIZER_ENABLED && selectedTab === 'insights' && agentName ? (
              <InsightsHeaderActions
                key={`${agent?.workspace ?? workspace}/${agent?.name ?? agentName}`}
                workspace={agent?.workspace ?? workspace}
                agent={agent?.name ?? agentName}
              />
            ) : (
              <AgentDetailCTAs
                tab={selectedTab}
                agentName={agentName}
                canDeploy={canDeploy}
                isAgentPending={isAgentPending}
                canRunEvaluation={canRunEvaluation}
                isDeploying={isDeploying}
                canOptimize={!isCreatingOptimization && canDeploy}
                deployButtonRef={deployButtonRef}
                onDeploy={onDeploy}
                onRunEvaluation={runEvaluation}
                onOptimize={openOptimize}
                onImportTraces={() => setImportTracesOpen(true)}
              />
            )}
          </>
        }
      >
        <TabsContent className="min-h-0 flex-1 overflow-auto p-0 pt-6" value="overview">
          <OverviewTab
            workspace={workspace}
            agent={agent}
            modelNames={modelNames}
            evals={agentEvals}
            isEvalsPending={isAgentEvalsPending}
            onRunAgent={() => setSelectedTab('chat')}
            onRunEvaluation={canRunEvaluation ? runEvaluation : undefined}
          />
        </TabsContent>

        <TabsContent className="min-h-0 flex-1 overflow-auto p-0 pt-6" value="evaluations">
          <RequiresAgentSource
            tab="evaluations"
            isTracesOnly={isTracesOnly}
            onCompleteRegistration={completeRegistration}
          >
            <EvaluationsTab
              workspace={workspace}
              agentName={agentName}
              evals={agentEvals}
              jobs={agentJobs}
            />
          </RequiresAgentSource>
        </TabsContent>

        {AGENT_OPTIMIZATIONS_ENABLED && (
          <TabsContent className="min-h-0 flex-1 overflow-auto p-0 pt-6" value="optimizations">
            <RequiresAgentSource
              tab="optimizations"
              isTracesOnly={isTracesOnly}
              onCompleteRegistration={completeRegistration}
            >
              <OptimizationsTab
                agentName={agentName}
                evals={agentEvals}
                isEvalsPending={isAgentEvalsPending}
                view={optimizationView}
                onOptimize={openOptimize}
                onViewChange={setOptimizationView}
                onUploadConfig={() => setLaunchOptimizeOpen(true)}
                onRunStrategy={setLaunchStrategy}
              />
            </RequiresAgentSource>
          </TabsContent>
        )}

        {INTAKE_ENABLED && (
          <TabsContent className="min-h-0 flex-1 overflow-auto p-0 pt-6" value="traces">
            <TracesTab
              workspace={workspace}
              agentName={agentName}
              deployment={selectedDeployment}
              onImportTraces={() => setImportTracesOpen(true)}
            />
          </TabsContent>
        )}

        {OPTIMIZER_ENABLED && (
          <TabsContent className="min-h-0 flex-1 overflow-auto p-0 pt-6" value="insights">
            <InsightsTab workspace={workspace} agentName={agentName} agent={agent} />
          </TabsContent>
        )}

        <TabsContent className="min-h-0 flex-1 overflow-auto p-0 pt-6" value="deployments">
          <RequiresAgentSource
            tab="deployments"
            isTracesOnly={isTracesOnly}
            onCompleteRegistration={completeRegistration}
          >
            <DeploymentsTab
              agentName={agentName}
              deployments={agentDeployments}
              isDeploymentsLoading={isDeploymentsLoading}
              isDeploying={isDeploying}
              onDeploy={onDeploy}
              onChat={switchToChat}
              onDelete={setDeleteDeploymentTarget}
              onViewLogs={viewLogs}
              canDeploy={canDeploy}
              isAgentPending={isAgentPending}
              specSource={specSource}
              workspace={workspace}
              pendingBuild={pendingBuildForAgent}
              buildError={buildErrorForAgent}
              onDismissBuildError={() => setBuildError(undefined)}
            />
          </RequiresAgentSource>
        </TabsContent>

        <TabsContent className="min-h-0 flex-1 overflow-auto p-0 pt-6" value="logs">
          <RequiresAgentSource
            tab="logs"
            isTracesOnly={isTracesOnly}
            onCompleteRegistration={completeRegistration}
          >
            <DeploymentLogsView workspace={workspace} deployment={selectedDeployment} />
          </RequiresAgentSource>
        </TabsContent>

        <TabsContent className="min-h-0 flex-1 overflow-hidden p-0 py-6" value="chat">
          <RequiresAgentSource
            tab="chat"
            isTracesOnly={isTracesOnly}
            onCompleteRegistration={completeRegistration}
          >
            <Flex gap="density-2xl" className="h-full min-h-0 w-full">
              <Stack
                gap="density-2xl"
                className="hidden h-full w-90 shrink-0 overflow-y-auto lg:flex"
              >
                <AgentRuntimePanel deployment={selectedDeployment} modelNames={modelNames} />
                <AgentToolsPanel
                  workspace={workspace}
                  config={agent?.config}
                  deployment={selectedDeployment}
                />
              </Stack>
              <Block className="h-full min-w-0 flex-1 overflow-hidden rounded-xl border border-base bg-surface-raised">
                <ChatPlaygroundContent
                  workspace={workspace}
                  agentName={agentName}
                  deployment={selectedDeployment}
                  hasHealthyDeployments={healthyDeployments.length > 0}
                  isDeploymentsLoading={isDeploymentsLoading}
                  isDeploying={isDeploying}
                  chatAreaRef={chatAreaRef}
                  onDeploy={onDeploy}
                  canDeploy={canDeploy}
                  isAgentPending={isAgentPending}
                />
              </Block>
            </Flex>
          </RequiresAgentSource>
        </TabsContent>
      </DetailPageLayout>
      <AgentConfigPanel
        open={configOpen}
        workspace={workspace}
        agent={agent}
        specSource={specSource}
        onClose={() => setConfigOpen(false)}
      />
      {agentName && importTracesOpen && (
        <ImportTracesModal
          open
          onClose={() => setImportTracesOpen(false)}
          workspace={workspace}
          agent={agentName}
        />
      )}
      {agentName && launchOptimizeOpen && (
        <LaunchOptimizeModal
          open
          onClose={() => setLaunchOptimizeOpen(false)}
          workspace={workspace}
          agentName={agentName}
        />
      )}
      {agentName && launchStrategy && (
        <LaunchOptimizeModal
          key={launchStrategy.name}
          open
          onClose={() => setLaunchStrategy(undefined)}
          workspace={workspace}
          agentName={agentName}
          strategy={launchStrategy}
        />
      )}
      {agentName && AGENT_CONTAINER_DEPLOYMENTS_ENABLED ? (
        <BuildThenDeploy
          key={agentName}
          workspace={workspace}
          agentName={agentName}
          onPendingChange={reportPendingBuild}
          onSubmitError={reportBuildError}
        />
      ) : null}
      {createDeploymentOpen && (
        <CreateDeploymentModal
          open
          agent={agentName}
          workspace={workspace}
          onClose={() => setCreateDeploymentOpen(false)}
        />
      )}
      {uploadOpen && agentName && (
        <NewAgentModal
          open
          workspace={workspace}
          // Names are unique and an agent cannot be replaced, so the upload needs a fresh one.
          initialName={`${agentName}-v2`}
          onClose={() => setUploadOpen(false)}
        />
      )}
      <WalkthroughCoachmarks
        walkthroughStep={walkthroughStep}
        deployButtonRef={deployButtonRef}
        tabsRef={tabsRef}
        chatAreaRef={chatAreaRef}
        onDismiss={endWalkthrough}
      />
      {deleteDeploymentTarget && (
        <DeleteConfirmationModal
          open
          entity="deployment"
          ids={[deleteDeploymentName ?? 'unnamed']}
          description="The agent stops serving requests from this deployment."
          successText={`Started deleting deployment '${deleteDeploymentName}'.`}
          onDelete={async () => {
            try {
              if (!deleteDeploymentName) {
                return false;
              }
              await deleteDeploymentMutation.mutateAsync({
                workspace,
                name: deleteDeploymentName,
              });
              return true;
            } catch {
              return false;
            }
          }}
          onClose={() => setDeleteDeploymentTarget(null)}
        />
      )}
    </AccessibleTitle>
  );
};
