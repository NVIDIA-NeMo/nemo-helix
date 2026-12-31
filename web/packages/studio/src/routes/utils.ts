// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getPartsFromNamedEntityRef, type NamedEntityRef } from '@nemo/common/src/namedEntity';
import {
  MODEL_PANEL_DEFAULT_TAB,
  type ModelPanelTab,
} from '@studio/components/sidePanels/ModelPanels/ModelPanel/constants';
import {
  ANONYMIZER_ENABLED,
  CUSTOMIZER_ENABLED,
  DASHBOARD_ROUTE_ENABLED,
  EVALS_BENCHMARKS_ENABLED,
  EVALS_ENABLED,
  EXPERIMENT_ENABLED,
  GUARDRAILS_ENABLED,
  INTAKE_ENABLED,
  MEMBERS_ENABLED,
  MODEL_DETAILS_ENABLED,
  MODEL_EVALUATION_FORM_ENABLED,
  OPTIMIZER_ENABLED,
  TASKSETS_ENABLED,
  VIRTUAL_MODELS_ROUTE_ENABLED,
} from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import {
  type AgentDetailTab,
  OPTIMIZATION_VIEW_PATHS,
  OptimizationView,
  VIEW_SEARCH_PARAM,
} from '@studio/routes/agents/AgentDetailRoute/tabs';
import type { NewAgentTab } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/type';
import { QUERY_PARAMETERS } from '@studio/routes/constants';
import {
  TASK_DETAIL_TABS,
  type TaskDetailTab,
} from '@studio/routes/evaluation/tasks/TaskDetailRoute/tabs';
import {
  TASKSET_DETAIL_TABS,
  type TasksetDetailTab,
} from '@studio/routes/evaluation/tasksets/TasksetDetailRoute/tabs';
import { FilesetDetailTab } from '@studio/routes/FilesetDetailRoute/constants';
import type { GuardrailChecksSubTab } from '@studio/routes/guardrails/GuardrailChecksTab/constants';
import { ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';
import { generatePath, type RouteObject } from 'react-router';

const gateRoutes = (enabled: boolean, routes: RouteObject | RouteObject[]) => {
  if (!enabled) {
    return [];
  }
  return Array.isArray(routes) ? routes : [routes];
};

export const gateCustomizationRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(CUSTOMIZER_ENABLED, routes);

export const gateModelDetailsRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(MODEL_DETAILS_ENABLED, routes);

export const gateDashboardRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(DASHBOARD_ROUTE_ENABLED, routes);

export const gateIntakeRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(INTAKE_ENABLED, routes);

export const gateAnonymizerRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(ANONYMIZER_ENABLED, routes);

export const gateModelEvaluationFormRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(MODEL_EVALUATION_FORM_ENABLED, routes);

export const gateEvaluationRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(EVALS_ENABLED, routes);

export const gateEvaluationBenchmarksRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(EVALS_ENABLED && EVALS_BENCHMARKS_ENABLED, routes);

export const gateTasksetRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(EVALS_ENABLED && TASKSETS_ENABLED, routes);

export const gateExperimentRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(EXPERIMENT_ENABLED, routes);

export const gateGuardrailsRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(GUARDRAILS_ENABLED, routes);

export const gateVirtualModelsRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(VIRTUAL_MODELS_ROUTE_ENABLED, routes);

export const gateMembersRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(MEMBERS_ENABLED, routes);

export const gateOptimizerRoutes = (routes: RouteObject | RouteObject[]) =>
  gateRoutes(OPTIMIZER_ENABLED, routes);

type WorkspacePathParams = {
  workspace: string;
};

type ModelRouteParams = {
  modelNamespace: string;
  modelName: string;
};

const getModelRouteParamsFromEntityRef = (model: NamedEntityRef): ModelRouteParams => {
  const { workspace, name } = getPartsFromNamedEntityRef(model);
  return { modelNamespace: workspace, modelName: name };
};

export const getCustomizationRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.customization, { workspace });
};

export const getCustomizationJobListRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.customizationJobList, { workspace });
};

export const getWorkspacePathParamsFromName = (workspace: string): WorkspacePathParams => {
  return { workspace };
};

export const getWorkspaceIndexRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.index, { workspace });
};

export const getWorkspaceDetailsDefaultRoute = (workspace: string) => {
  if (DASHBOARD_ROUTE_ENABLED) {
    return getWorkspaceDashboardRoute(workspace);
  }
  return getAgentsListRoute(workspace);
};

export const getWorkspaceDashboardRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.dashboard, { workspace });
};

export const getWorkspaceJobsRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.jobs, { workspace });
};

export const getWorkspaceJobDetailRoute = (workspace: string, jobName: string) => {
  return generatePath(ROUTES.workspace.jobDetail, { workspace, jobName });
};

export const getWorkspaceBaseModelsRoute = (
  workspace: string,
  options?: { model?: string; tab?: ModelPanelTab; searchParams?: URLSearchParams }
): string => {
  const path = options?.model
    ? generatePath(ROUTES.workspace.baseModelsModel, {
        workspace,
        modelName: options.model,
        modelTab: options.tab ?? MODEL_PANEL_DEFAULT_TAB,
      })
    : generatePath(ROUTES.workspace.baseModels, { workspace });

  const query = options?.searchParams?.toString();
  return query ? `${path}?${query}` : path;
};

export const getWorkspaceNewModelRoute = (workspace: string, searchParams?: URLSearchParams) => {
  const path = generatePath(ROUTES.workspace.baseModelsNew, { workspace });
  const query = searchParams?.toString();
  return query ? `${path}?${query}` : path;
};

export const getWorkspaceDatasetsRoute = (workspace: string) =>
  generatePath(ROUTES.workspace.datasets, { workspace });

export const getWorkspaceFilesetsRoute = (workspace: string) => {
  const searchParams = new URLSearchParams(window.location.search);
  const baseUrl = generatePath(ROUTES.workspace.filesets, { workspace });

  return searchParams.size ? `${baseUrl}?${searchParams.toString()}` : baseUrl;
};

export const getWorkspaceCustomizationJobDetailsRoute = (
  workspace: string,
  customizationJobName: string
) => {
  return generatePath(ROUTES.workspace.customizationJobDetails, {
    workspace,
    customizationJobName,
  });
};

// Details is the page's default, so its URL has no tab segment.
const toModelTabSegment = (tab?: ModelDetailTab) =>
  tab === ModelDetailTab.Details ? undefined : tab;

export const getModelDetailRoute = (
  workspace: string,
  modelName: string,
  options?: { adapterName?: string; tab?: ModelDetailTab }
) => {
  const modelTab = toModelTabSegment(options?.tab);
  if (options?.adapterName) {
    return generatePath(ROUTES.workspace.modelAdapterDetail, {
      workspace,
      modelName,
      adapterName: options.adapterName,
      modelTab,
    });
  }
  return generatePath(ROUTES.workspace.modelDetail, { workspace, modelName, modelTab });
};

/** The model detail page of a catalog model. */
export const getBaseModelDetailRoute = (
  workspace: string,
  modelName: string,
  tab?: ModelDetailTab
) =>
  generatePath(ROUTES.workspace.baseModelsModel, {
    workspace,
    modelName,
    modelTab: toModelTabSegment(tab),
  });

const getCustomizationJobListPath = (
  workspace: string,
  options?: { model?: string; adapter?: string; tab?: ModelPanelTab }
): string => {
  if (!options?.model) {
    return generatePath(ROUTES.workspace.customizationJobList, { workspace });
  }
  const modelTab = options.tab ?? MODEL_PANEL_DEFAULT_TAB;
  if (options.adapter) {
    return generatePath(ROUTES.workspace.modelAdapterDetail, {
      workspace,
      modelName: options.model,
      adapterName: options.adapter,
      modelTab,
    });
  }
  return generatePath(ROUTES.workspace.modelDetail, {
    workspace,
    modelName: options.model,
    modelTab,
  });
};

export const getWorkspaceCustomizationJobListRoute = (
  workspace: string,
  options?: {
    model?: string;
    adapter?: string;
    tab?: ModelPanelTab;
    searchParams?: URLSearchParams;
  }
): string => {
  const path = getCustomizationJobListPath(workspace, options);
  const query = options?.searchParams?.toString();
  return query ? `${path}?${query}` : path;
};

export const getWorkspaceEvaluationRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.evaluation, { workspace });
};

export const getWorkspaceInferenceProvidersRoute = (workspace: string): string => {
  return generatePath(ROUTES.workspace.inferenceProviders, { workspace });
};

export const getWorkspaceNewInferenceProviderRoute = (
  workspace: string,
  options: { preset?: string } = {}
): string => {
  const path = generatePath(ROUTES.workspace.inferenceProvidersNew, { workspace });
  return options.preset
    ? `${path}?${new URLSearchParams({ [QUERY_PARAMETERS.preset]: options.preset })}`
    : path;
};

export const getWorkspaceVirtualModelsRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.virtualModels, { workspace });
};

export const getVirtualModelDetailRoute = (workspace: string, virtualModelName: string): string => {
  return generatePath(ROUTES.workspace.virtualModelDetail, { workspace, virtualModelName });
};

export const getVirtualModelDetailsRoute = (
  workspace: string,
  virtualModelName: string
): string => {
  return generatePath(ROUTES.workspace.virtualModelDetails, { workspace, virtualModelName });
};

export const getVirtualModelChatRoute = (workspace: string, virtualModelName: string): string => {
  return generatePath(ROUTES.workspace.virtualModelChat, { workspace, virtualModelName });
};

export const getWorkspaceDeploymentsRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.deployments, { workspace });
};

/**
 * Create Deployment wizard page.
 *
 * `model` and `fileset` prefill the Workspace source; `model` wins when both are
 * given, matching the wizard's own precedence.
 */
export const getWorkspaceNewDeploymentRoute = (
  workspace: string,
  options?: { model?: string; fileset?: string }
) => {
  const path = generatePath(ROUTES.workspace.deploymentsNew, { workspace });
  const searchParams = new URLSearchParams();
  if (options?.model) {
    searchParams.set(QUERY_PARAMETERS.model, options.model);
  } else if (options?.fileset) {
    searchParams.set(QUERY_PARAMETERS.fileset, options.fileset);
  }
  const query = searchParams.toString();
  return query ? `${path}?${query}` : path;
};

/** Default segment for the deployment details side panel URL. */
export const DEPLOYMENT_DETAILS_PANEL_VIEW_DETAILS = 'details' as const;

export const getWorkspaceDeploymentDetailsRoute = (
  workspace: string,
  deploymentName: string,
  panelView: string = DEPLOYMENT_DETAILS_PANEL_VIEW_DETAILS
) => {
  return generatePath(ROUTES.workspace.deploymentsDeployment, {
    workspace,
    deploymentName: deploymentName,
    deploymentPanelView: panelView,
  });
};

export const getWorkspaceSafeSynthesizerRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.safeSynthesizer, { workspace });
};

export const getEvaluationRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.evaluation, { workspace });
};

export const getEvaluationMetricsRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.evaluationMetrics, { workspace });
};

export const getNewEvaluationMetricRoute = (workspace: string, options?: { model?: string }) => {
  const searchParams = new URLSearchParams();
  if (options?.model) {
    searchParams.append('model', options.model);
  }
  const baseUrl = generatePath(ROUTES.workspace.evaluationMetricNew, {
    workspace,
  });
  return searchParams.size ? `${baseUrl}?${searchParams.toString()}` : baseUrl;
};

export const getEvaluationMetricDetailsRoute = (workspace: string, metricId: string) => {
  return generatePath(ROUTES.workspace.evaluationMetricDetails, {
    workspace,
    id: metricId,
  });
};

/** Run panel without a pre-selected metric (user picks from within the panel). */
export const getEvaluationMetricsRunRoute = (workspace: string, options?: { model?: string }) => {
  const basePath = generatePath(ROUTES.workspace.evaluationMetricsRun, { workspace });
  if (options?.model) {
    return `${basePath}?${QUERY_PARAMETERS.model}=${encodeURIComponent(options.model)}`;
  }
  return generatePath(ROUTES.workspace.evaluationMetricsRun, { workspace });
};

/** Run panel pre-populated for a specific metric. */
export const getEvaluationMetricRunRoute = (
  workspace: string,
  metricId: string,
  options?: { model?: string }
) => {
  const basePath = generatePath(ROUTES.workspace.evaluationMetricRun, { workspace, id: metricId });
  if (options?.model) {
    return `${basePath}?${QUERY_PARAMETERS.model}=${encodeURIComponent(options.model)}`;
  }
  return basePath;
};

export const getEvaluationBenchmarkListRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.evaluationBenchmarks, { workspace });
};

export const getEvaluationBenchmarkDetailsRoute = (workspace: string, benchmarkName: string) => {
  return generatePath(ROUTES.workspace.evaluationBenchmarkDetails, {
    workspace,
    benchmarkName,
  });
};

export const getEvaluationResultsRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.evaluationResults, { workspace });
};

/** The Run Model Evaluation wizard, optionally opened with `model` already chosen. */
export const getEvaluationNewRoute = (workspace: string, options?: { model?: string }) => {
  const basePath = generatePath(ROUTES.workspace.evaluationNew, { workspace });
  if (options?.model) {
    return `${basePath}?${QUERY_PARAMETERS.model}=${encodeURIComponent(options.model)}`;
  }
  return basePath;
};

export const getEvaluationResultDetailsRoute = (workspace: string, jobName: string) => {
  return generatePath(ROUTES.workspace.evaluationResultDetails, {
    workspace,
    id: jobName,
  });
};

export const getExperimentRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.experiment, { workspace });
};

export const getExperimentDetailRoute = (workspace: string, experimentName: string) => {
  return generatePath(ROUTES.workspace.experimentDetail, {
    workspace,
    experimentName: experimentName,
  });
};

export const getEvaluationDetailRoute = (
  workspace: string,
  experimentName: string,
  evaluationName: string,
  evidenceId?: string
) => {
  const path = generatePath(ROUTES.workspace.evaluationDetail, {
    workspace,
    experimentName: experimentName,
    evaluationName: evaluationName,
  });
  return evidenceId ? `${path}?${new URLSearchParams({ evaluationId: evidenceId })}` : path;
};

export const getEvaluationSessionDetailRoute = (
  workspace: string,
  experimentName: string,
  evaluationName: string,
  sessionId: string
): string => {
  return generatePath(ROUTES.workspace.evaluationSessionDetail, {
    workspace,
    experimentName: experimentName,
    evaluationName: evaluationName,
    sessionId: sessionId,
  });
};

export const getEvaluationSessionTraceDetailRoute = (
  workspace: string,
  experimentName: string,
  evaluationName: string,
  sessionId: string,
  traceId: string,
  options?: { spanId?: string }
): string => {
  const path = getEvaluationSessionDetailRoute(
    workspace,
    experimentName,
    evaluationName,
    sessionId
  );
  const searchParams = new URLSearchParams({ [QUERY_PARAMETERS.traceId]: traceId });
  if (options?.spanId) {
    searchParams.set(QUERY_PARAMETERS.spanId, options.spanId);
  }
  return `${path}?${searchParams.toString()}`;
};

/** The "how do you want to start?" selection page. */
export const getNewCustomizationJobRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.newCustomizationJob, { workspace });
};

/**
 * The full fine-tuning form. `model` preselects a base model, for entry points that
 * already know which one the user means.
 */
export const getNewCustomizationFormRoute = (workspace: string, options?: { model?: string }) => {
  const basePath = generatePath(ROUTES.workspace.newCustomizationJobScratch, { workspace });
  if (options?.model) {
    return `${basePath}?${QUERY_PARAMETERS.model}=${encodeURIComponent(options.model)}`;
  }
  return basePath;
};

export const getNewFilesetRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.filesetNew, { workspace });
};

export const getTasksRoute = (workspace: string) =>
  generatePath(ROUTES.workspace.tasks, { workspace });

/** A task's page; a tab other than the first gets its own path segment. */
export const getTaskDetailRoute = (workspace: string, taskName: string, tab?: TaskDetailTab) =>
  tab && tab !== TASK_DETAIL_TABS[0].value
    ? generatePath(ROUTES.workspace.taskDetailTab, { workspace, taskName, taskTab: tab })
    : generatePath(ROUTES.workspace.taskDetail, { workspace, taskName });

export const getTasksetsRoute = (workspace: string) =>
  generatePath(ROUTES.workspace.tasksets, { workspace });

/** A taskset's page at a tab (a tab other than the first gets its own path segment). */
export const getTasksetDetailRoute = (
  workspace: string,
  tasksetName: string,
  tab?: TasksetDetailTab
) =>
  tab && tab !== TASKSET_DETAIL_TABS[0].value
    ? generatePath(ROUTES.workspace.tasksetDetailTab, { workspace, tasksetName, tasksetTab: tab })
    : generatePath(ROUTES.workspace.tasksetDetail, { workspace, tasksetName });

export const getSecretsRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.secrets, { workspace });
};

export const getGuardrailsRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.guardrails, { workspace });
};

export const getOptimizerRoute = (workspace: string, options: { agentName?: string } = {}) => {
  return options.agentName
    ? getAgentTabRoute(workspace, options.agentName, 'insights')
    : getAgentsListRoute(workspace);
};

export const getOptimizerInsightRoute = (workspace: string, insightId: string) => {
  return generatePath(ROUTES.workspace.optimizerInsight, { workspace, insightId });
};

export const getGuardrailDetailRoute = (workspace: string, guardrailConfigName: string) => {
  return generatePath(ROUTES.workspace.guardrailDetail, {
    workspace,
    guardrailConfigName,
  });
};

export const getGuardrailConfigRoute = (workspace: string, guardrailConfigName: string) => {
  return generatePath(ROUTES.workspace.guardrailConfig, {
    workspace,
    guardrailConfigName,
  });
};

export const getGuardrailChecksRoute = (workspace: string, guardrailConfigName: string) => {
  return generatePath(ROUTES.workspace.guardrailChecks, {
    workspace,
    guardrailConfigName,
  });
};

export const getGuardrailVirtualModelsRoute = (workspace: string, guardrailConfigName: string) => {
  return generatePath(ROUTES.workspace.guardrailVirtualModels, {
    workspace,
    guardrailConfigName,
  });
};

export const getGuardrailChecksSubTabRoute = (
  workspace: string,
  guardrailConfigName: string,
  subTab: GuardrailChecksSubTab
): ReturnType<typeof generatePath> => {
  return generatePath(ROUTES.workspace.guardrailChecksSubTab, {
    workspace,
    guardrailConfigName,
    guardrailChecksSubTab: subTab,
  });
};

export const getWorkspaceSettingsRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.settings, { workspace });
};

export const getWorkspaceMembersRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.members, { workspace });
};

export const getModelCompareRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.modelCompare, { workspace });
};

export interface FilesetDetailRouteOptions {
  tab?: FilesetDetailTab;
  folder?: string;
  file?: string;
}

/** Builds a detail-page URL from a section's index and tab route patterns. */
const buildFilesetDetailRoute = (
  routes: { index: string; tab: string },
  workspace: string,
  filesetName: string,
  options?: FilesetDetailRouteOptions
) => {
  // Folder and file selection only render on the Files tab, so default to it.
  const tab =
    options?.tab ?? (options?.folder || options?.file ? FilesetDetailTab.Files : undefined);
  const base = tab
    ? generatePath(routes.tab, { workspace, filesetName, filesetTab: tab })
    : generatePath(routes.index, { workspace, filesetName });
  const search = new URLSearchParams();
  if (options?.folder) {
    search.set(QUERY_PARAMETERS.filesetFolder, options.folder);
  }
  if (options?.file) {
    search.set(QUERY_PARAMETERS.file, options.file);
  }
  return search.size ? `${base}?${search.toString()}` : base;
};

export const getFilesetDetailRoute = (
  workspace: string,
  filesetName: string,
  options?: FilesetDetailRouteOptions
) =>
  buildFilesetDetailRoute(
    { index: ROUTES.workspace.filesetDetail, tab: ROUTES.workspace.filesetDetailTab },
    workspace,
    filesetName,
    options
  );

/** The same detail page as `getFilesetDetailRoute`, under the Datasets section. */
export const getDatasetDetailRoute = (
  workspace: string,
  filesetName: string,
  options?: FilesetDetailRouteOptions
) =>
  buildFilesetDetailRoute(
    { index: ROUTES.workspace.datasetDetail, tab: ROUTES.workspace.datasetDetailTab },
    workspace,
    filesetName,
    options
  );

/** Accepts a bare fileset name or a `workspace/name` reference. */
export const getFilesetRoute = (
  workspace: string,
  filesetRef: string,
  options?: FilesetDetailRouteOptions
) => getFilesetDetailRoute(workspace, filesetRef.split('/').pop() ?? filesetRef, options);

export const getIntakeTracesRoute = (workspace: string, options: { agentName?: string } = {}) => {
  return options.agentName
    ? getAgentTabRoute(workspace, options.agentName, 'traces')
    : getAgentsListRoute(workspace);
};

export const getIntakeSessionRoute = (workspace: string, sessionId: string) => {
  return generatePath(ROUTES.workspace.intakeSession, {
    workspace,
    sessionId: sessionId,
  });
};

export const getIntakeSessionTraceRoute = (
  workspace: string,
  sessionId: string,
  traceId: string,
  options?: { spanId?: string }
) => {
  const searchParams = new URLSearchParams({ [QUERY_PARAMETERS.traceId]: traceId });
  if (options?.spanId) {
    searchParams.set(QUERY_PARAMETERS.spanId, options.spanId);
  }
  return `${getIntakeSessionRoute(workspace, sessionId)}?${searchParams.toString()}`;
};

export const getSafeSynthesizerRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.safeSynthesizer, { workspace });
};

export const getNewSafeSynthesizerRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.safeSynthesizerNew, { workspace });
};

export const getGenerateJobRoute = (workspace: string, safeSynthesizerJobName: string) => {
  return generatePath(ROUTES.workspace.safeSynthesizerJob, {
    workspace,
    safeSynthesizerJobName,
  });
};

export const getGenerateJobReportTabRoute = (
  workspace: string,
  safeSynthesizerJobName: string,
  safeSynthesizerReportTab: string
) =>
  generatePath(ROUTES.workspace.safeSynthesizerJobReportTab, {
    workspace,
    safeSynthesizerJobName,
    safeSynthesizerReportTab,
  });

export const getGenerateJobReportRoute = (workspace: string, safeSynthesizerJobName: string) => {
  return generatePath(ROUTES.workspace.safeSynthesizerJobReport, {
    workspace,
    safeSynthesizerJobName,
  });
};

export const getDataDesignerRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.dataDesigner, { workspace });
};

export const getDataDesignerJobListRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.dataDesignerJobList, { workspace });
};

export const getDataDesignerJobDetailsRoute = (workspace: string, dataDesignerJobName: string) => {
  return generatePath(ROUTES.workspace.dataDesignerJobDetails, {
    workspace,
    dataDesignerJobName,
  });
};

export const getNewDataDesignerJobRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.dataDesignerJobNew, { workspace });
};

export const getDataDesignerJobBuildRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.dataDesignerJobBuild, { workspace });
};

/** Not linked from any UI — reachable only by typing the URL. */
export const getLegacyNewDataDesignerJobRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.dataDesignerJobNewLegacy, { workspace });
};

export const getWorkspaceAnonymizerRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.anonymizer, { workspace });
};

export const getNewAnonymizerRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.anonymizerNew, { workspace });
};

export const getAnonymizerJobRoute = (workspace: string, anonymizerJobName: string) => {
  return generatePath(ROUTES.workspace.anonymizerJob, { workspace, anonymizerJobName });
};

export const getAnonymizerEvaluateJobRoute = (
  workspace: string,
  anonymizerEvaluateJobName: string
) => {
  return generatePath(ROUTES.workspace.anonymizerEvaluateJob, {
    workspace,
    anonymizerEvaluateJobName,
  });
};

export const getModelChatRoute = (model: NamedEntityRef) => {
  const { modelNamespace, modelName } = getModelRouteParamsFromEntityRef(model);
  return generatePath(ROUTES.models.modelChat, { modelNamespace, modelName });
};

export const getAgentsListRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.agentsList, { workspace });
};

export const getNewAgentRoute = (workspace: string, method: NewAgentTab) => {
  const path = generatePath(ROUTES.workspace.agentsNew, { workspace });
  return `${path}?${new URLSearchParams({ [QUERY_PARAMETERS.method]: method })}`;
};

export const getAgentDetailRoute = (workspace: string, agentName: string) => {
  return generatePath(ROUTES.workspace.agentDetail, { workspace, agentName });
};

export const getAgentTabRoute = (workspace: string, agentName: string, tab: AgentDetailTab) =>
  `${getAgentDetailRoute(workspace, agentName)}/${tab}`;

export const getAgentSessionsTabRoute = (workspace: string, agentName: string) =>
  `${getAgentTabRoute(workspace, agentName, 'traces')}?${VIEW_SEARCH_PARAM}=sessions`;

export const getAgentSessionRoute = (workspace: string, agentName: string, sessionId: string) =>
  generatePath(ROUTES.workspace.agentSession, { workspace, agentName, sessionId });

export const getAgentEvaluationsTabRoute = (workspace: string, agentName: string) => {
  return getAgentTabRoute(workspace, agentName, 'evaluations');
};

export const getAgentOptimizationsTabRoute = (workspace: string, agentName: string) => {
  return getAgentTabRoute(workspace, agentName, 'optimizations');
};

/** The Run Agent Evaluation wizard, opened on its last step when re-running `sourceEvaluation`. */
export const getAgentRunEvaluationRoute = (
  workspace: string,
  agentName: string,
  sourceEvaluation?: string
) => {
  const path = generatePath(ROUTES.workspace.agentEvaluationNew, { workspace, agentName });
  return sourceEvaluation ? `${path}?${new URLSearchParams({ source: sourceEvaluation })}` : path;
};

export const getAgentOptimizationViewRoute = (
  workspace: string,
  agentName: string,
  view: OptimizationView
) => `${getAgentDetailRoute(workspace, agentName)}/${OPTIMIZATION_VIEW_PATHS[view]}`;

export const getAgentOptimizeRoute = (workspace: string, agentName: string) =>
  getAgentOptimizationViewRoute(workspace, agentName, OptimizationView.Strategy);

export const getAgentOptimizationDetailRoute = (workspace: string, optimizeJobName: string) => {
  return generatePath(ROUTES.workspace.agentOptimizationDetail, {
    workspace,
    optimizeJobName,
  });
};

export const getAgentDeploymentDetailRoute = (workspace: string, agentDeploymentName: string) => {
  return generatePath(ROUTES.workspace.agentDeploymentDetail, {
    workspace,
    agentDeploymentName,
  });
};

export const getAgentMonitorRoute = (workspace: string) => {
  return generatePath(ROUTES.workspace.agentMonitor, { workspace });
};

export const getAgentEvaluationDetailRoute = (workspace: string, agentEvalJobName: string) => {
  return generatePath(ROUTES.workspace.agentEvaluationDetail, {
    workspace,
    agentEvalJobName,
  });
};
