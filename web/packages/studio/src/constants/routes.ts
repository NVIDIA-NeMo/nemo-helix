/*
 * SPDX-FileCopyrightText: Copyright (c) 2022-2023 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * NVIDIA CORPORATION, its affiliates and licensors retain all intellectual
 * property and proprietary rights in and to this material, related
 * documentation and any modifications thereto. Any use, reproduction,
 * disclosure or distribution of this material and related documentation
 * without an express license agreement from NVIDIA CORPORATION or
 * its affiliates is strictly prohibited.
 */

export const ROUTE_PARAMS = {
  completionId: 'completionId',
  evaluationJobId: 'id',
  customizationJobId: 'customizationJobId',
  customizationJobName: 'customizationJobName',
  filesetId: 'filesetId',
  filesetName: 'filesetName',
  filesetTab: 'filesetTab',
  filePathEncoded: 'filePathEncoded',
  folderPathEncoded: 'folderPathEncoded',
  workspace: 'workspace',
  modelNamespace: 'modelNamespace',
  modelName: 'modelName',
  adapterName: 'adapterName',
  modelTab: 'modelTab',
  evalConfigNamespace: 'configNamespace',
  evalConfigName: 'configName',
  safeSynthesizerJobName: 'safeSynthesizerJobName',
  safeSynthesizerReportTab: 'safeSynthesizerReportTab',
  dataDesignerJobName: 'dataDesignerJobName',
  sessionId: 'sessionId',
  anonymizerJobName: 'anonymizerJobName',
  anonymizerEvaluateJobName: 'anonymizerEvaluateJobName',
  deploymentConfigName: 'deploymentConfigName',
  deploymentName: 'deploymentName',
  /** Side panel mode under deployments (e.g. `details`). */
  deploymentPanelView: 'deploymentPanelView',
  agentName: 'agentName',
  agentDeploymentName: 'agentDeploymentName',
  agentEvalJobName: 'agentEvalJobName',
  optimizeJobName: 'optimizeJobName',
  jobName: 'jobName',
  /** Benchmark entity name segment under evaluation/benchmarks/:name */
  benchmarkName: 'benchmarkName',
  tasksetName: 'tasksetName',
  tasksetTab: 'tasksetTab',
  taskName: 'taskName',
  taskTab: 'taskTab',
  experimentName: 'experimentName',
  insightId: 'insightId',
  evaluationName: 'evaluationName',
  guardrailConfigName: 'guardrailConfigName',
  guardrailChecksSubTab: 'guardrailChecksSubTab',
  virtualModelName: 'virtualModelName',
  pluginName: 'pluginName',
} as const;

// Just an alias to make the routes more readable
const P = ROUTE_PARAMS;

export const ROUTES = {
  auth: {
    success: '/auth/success',
  },
  workspace: {
    /**  Just redirects to the workspace dashboard route */
    index: `/workspaces/:${P.workspace}`,
    dashboard: `/workspaces/:${P.workspace}/dashboard`,
    jobs: `/workspaces/:${P.workspace}/jobs`,
    jobDetail: `/workspaces/:${P.workspace}/jobs/:${P.jobName}`,
    newCustomizationJob: `/workspaces/:${P.workspace}/fine-tune/new`,
    /**
     * The full fine-tuning form. A sibling route rather than a step inside
     * `newCustomizationJob`, so it survives a reload and answers to browser back.
     * Named for the "build from scratch" tile that reaches it, but it also serves
     * the template hand-off, `?model=` deep links, and Clone.
     */
    newCustomizationJobScratch: `/workspaces/:${P.workspace}/fine-tune/new/scratch`,
    baseModels: `/workspaces/:${P.workspace}/base-models`,
    /** Create Model form; `~new` so it can't collide with a model named `new`. */
    baseModelsNew: `/workspaces/:${P.workspace}/base-models/~new`,
    /** Model detail page; with model details off, the catalog with that model's panel open */
    baseModelsModel: `/workspaces/:${P.workspace}/base-models/:${P.modelName}/:${P.modelTab}?`,
    evaluation: `/workspaces/:${P.workspace}/evaluation`,
    /** Dataset-driven model evaluation builder. */
    evaluationNew: `/workspaces/:${P.workspace}/evaluation/new`,
    evaluationMetrics: `/workspaces/:${P.workspace}/evaluation/metrics`,
    evaluationMetricNew: `/workspaces/:${P.workspace}/evaluation/metrics/new`,
    /** Run panel without a pre-selected metric — user picks from within the panel */
    evaluationMetricsRun: `/workspaces/:${P.workspace}/evaluation/metrics/run`,
    evaluationMetricDetails: `/workspaces/:${P.workspace}/evaluation/metrics/:${P.evaluationJobId}`,
    evaluationMetricRun: `/workspaces/:${P.workspace}/evaluation/metrics/:${P.evaluationJobId}/run`,
    evaluationBenchmarks: `/workspaces/:${P.workspace}/evaluation/benchmarks`,
    evaluationBenchmarkDetails: `/workspaces/:${P.workspace}/evaluation/benchmarks/:${P.benchmarkName}`,
    evaluationResults: `/workspaces/:${P.workspace}/evaluation/results`,
    /** Read-only taskset library (gated by VITE_FF_TASKSETS_ENABLED). */
    tasksets: `/workspaces/:${P.workspace}/evaluation/tasksets`,
    tasksetDetail: `/workspaces/:${P.workspace}/evaluation/tasksets/:${P.tasksetName}`,
    tasksetDetailTab: `/workspaces/:${P.workspace}/evaluation/tasksets/:${P.tasksetName}/:${P.tasksetTab}`,
    /** Read-only task library, gated with tasksets. */
    tasks: `/workspaces/:${P.workspace}/evaluation/tasks`,
    taskDetail: `/workspaces/:${P.workspace}/evaluation/tasks/:${P.taskName}`,
    taskDetailTab: `/workspaces/:${P.workspace}/evaluation/tasks/:${P.taskName}/:${P.taskTab}`,
    evaluationResultDetails: `/workspaces/:${P.workspace}/evaluation/results/:${P.evaluationJobId}`,
    /** Empty landing page for the EXPERIMENT feature (gated by VITE_FF_EXPERIMENT). */
    experiment: `/workspaces/:${P.workspace}/experiment`,
    experimentDetail: `/workspaces/:${P.workspace}/experiment/:${P.experimentName}`,
    evaluationDetail: `/workspaces/:${P.workspace}/experiment/:${P.experimentName}/:${P.evaluationName}`,
    evaluationSessionDetail: `/workspaces/:${P.workspace}/experiment/:${P.experimentName}/:${P.evaluationName}/sessions/:${P.sessionId}`,
    customization: `/workspaces/:${P.workspace}/fine-tune`,
    customizationJobList: `/workspaces/:${P.workspace}/fine-tune/models`,
    /** Under `jobs` so no job name can be shadowed by a tab (`new`, `models`). */
    customizationJobDetails: `/workspaces/:${P.workspace}/fine-tune/jobs/:${P.customizationJobName}`,
    /** Nested under fine-tune so the Fine-tuning nav item stays active. */
    modelDetail: `/workspaces/:${P.workspace}/fine-tune/models/:${P.modelName}/:${P.modelTab}?`,
    modelAdapterDetail: `/workspaces/:${P.workspace}/fine-tune/models/:${P.modelName}/adapters/:${P.adapterName}/:${P.modelTab}?`,
    /** Filesets scoped to `purpose: dataset`. */
    datasets: `/workspaces/:${P.workspace}/datasets`,
    /** The fileset detail page for a dataset, kept under the Datasets section. */
    datasetDetail: `/workspaces/:${P.workspace}/datasets/:${P.filesetName}`,
    datasetDetailTab: `/workspaces/:${P.workspace}/datasets/:${P.filesetName}/:${P.filesetTab}`,
    filesets: `/workspaces/:${P.workspace}/filesets`,
    /**
     * Create Fileset form. `~new`, not `new`, so it can't shadow a fileset named
     * `new` at `filesetDetail` (same reasoning as `deploymentsNew`).
     */
    filesetNew: `/workspaces/:${P.workspace}/filesets/~new`,
    /**
     * Unified fileset detail page. One route serves all purposes — the page
     * branches on `fileset.purpose` to render Model/Dataset/Generic card content.
     * On its own it redirects to the default tab.
     */
    filesetDetail: `/workspaces/:${P.workspace}/filesets/:${P.filesetName}`,
    /** A tab of the fileset detail page; `filesetTab` is a `FilesetDetailTab`. */
    filesetDetailTab: `/workspaces/:${P.workspace}/filesets/:${P.filesetName}/:${P.filesetTab}`,
    inferenceProviders: `/workspaces/:${P.workspace}/inference-providers`,
    inferenceProvidersNew: `/workspaces/:${P.workspace}/inference-providers/~new`,
    virtualModels: `/workspaces/:${P.workspace}/virtual-models`,
    virtualModelDetail: `/workspaces/:${P.workspace}/virtual-models/:${P.virtualModelName}`,
    virtualModelDetails: `/workspaces/:${P.workspace}/virtual-models/:${P.virtualModelName}/details`,
    virtualModelChat: `/workspaces/:${P.workspace}/virtual-models/:${P.virtualModelName}/chat`,
    deploymentConfigs: `/workspaces/:${P.workspace}/deployment-configs`,
    deployments: `/workspaces/:${P.workspace}/deployments`,
    /**
     * Dedicated Create Deployment wizard page.
     *
     * `~new`, not `new`: `~` is outside the entity-name charset (see
     * `resourceRefRegExp`), so this segment can never collide with a deployment
     * name — including if deployments ever get a single-segment detail route.
     */
    deploymentsNew: `/workspaces/:${P.workspace}/deployments/~new`,
    /** Deployments list with details side panel (deployment name + panel segment, e.g. `details`). */
    deploymentsDeployment: `/workspaces/:${P.workspace}/deployments/:${P.deploymentName}/:${P.deploymentPanelView}`,
    intakeSession: `/workspaces/:${P.workspace}/intake/sessions/:${P.sessionId}`,
    safeSynthesizer: `/workspaces/:${P.workspace}/safe-synthesizer`,
    safeSynthesizerNew: `/workspaces/:${P.workspace}/safe-synthesizer/new`,
    safeSynthesizerJob: `/workspaces/:${P.workspace}/safe-synthesizer/job/:${P.safeSynthesizerJobName}`,
    safeSynthesizerJobReport: `/workspaces/:${P.workspace}/safe-synthesizer/job/:${P.safeSynthesizerJobName}/report`,
    safeSynthesizerJobReportTab: `/workspaces/:${P.workspace}/safe-synthesizer/job/:${P.safeSynthesizerJobName}/report/:${P.safeSynthesizerReportTab}`,
    dataDesigner: `/workspaces/:${P.workspace}/data-designer`,
    dataDesignerJobList: `/workspaces/:${P.workspace}/data-designer/jobs`,
    dataDesignerJobDetails: `/workspaces/:${P.workspace}/data-designer/jobs/:${P.dataDesignerJobName}`,
    dataDesignerJobNew: `/workspaces/:${P.workspace}/data-designer/new`,
    dataDesignerJobBuild: `/workspaces/:${P.workspace}/data-designer/new/build`,
    /** Legacy job-creation form, not linked from any UI — reachable only by typing the URL. */
    dataDesignerJobNewLegacy: `/workspaces/:${P.workspace}/data-designer/new/legacy`,
    anonymizer: `/workspaces/:${P.workspace}/anonymizer`,
    anonymizerNew: `/workspaces/:${P.workspace}/anonymizer/new`,
    anonymizerJob: `/workspaces/:${P.workspace}/anonymizer/:${P.anonymizerJobName}`,
    anonymizerEvaluateJob: `/workspaces/:${P.workspace}/anonymizer/evaluations/:${P.anonymizerEvaluateJobName}`,
    secrets: `/workspaces/:${P.workspace}/secrets`,
    guardrails: `/workspaces/:${P.workspace}/guardrails`,
    optimizerInsight: `/workspaces/:${P.workspace}/optimizer/:${P.insightId}`,
    guardrailDetail: `/workspaces/:${P.workspace}/guardrails/:${P.guardrailConfigName}`,
    guardrailConfig: `/workspaces/:${P.workspace}/guardrails/:${P.guardrailConfigName}/config`,
    guardrailChecks: `/workspaces/:${P.workspace}/guardrails/:${P.guardrailConfigName}/checks`,
    guardrailChecksSubTab: `/workspaces/:${P.workspace}/guardrails/:${P.guardrailConfigName}/checks/:${P.guardrailChecksSubTab}`,
    guardrailVirtualModels: `/workspaces/:${P.workspace}/guardrails/:${P.guardrailConfigName}/virtual-models`,
    settings: `/workspaces/:${P.workspace}/settings`,
    /** Workspace members and role-based access (Entities role bindings) */
    members: `/workspaces/:${P.workspace}/members`,
    agentsList: `/workspaces/:${P.workspace}/agents`,
    agentsNew: `/workspaces/:${P.workspace}/agents/~new`,
    agentDetail: `/workspaces/:${P.workspace}/agents/:${P.agentName}`,
    agentSession: `/workspaces/:${P.workspace}/agents/:${P.agentName}/sessions/:${P.sessionId}`,
    agentEvaluationNew: `/workspaces/:${P.workspace}/agents/:${P.agentName}/evaluations/new`,
    agentDeploymentsList: `/workspaces/:${P.workspace}/agent-deployments`,
    agentDeploymentDetail: `/workspaces/:${P.workspace}/agent-deployments/:${P.agentDeploymentName}`,
    /** Detail view for a single agent-evaluation job. */
    agentEvaluationDetail: `/workspaces/:${P.workspace}/agents/evaluations/jobs/:${P.agentEvalJobName}`,
    agentEvaluationDetailLegacy: `/workspaces/:${P.workspace}/agents/evaluations/:${P.agentEvalJobName}`,
    agentOptimizationDetail: `/workspaces/:${P.workspace}/agents/optimizations/jobs/:${P.optimizeJobName}`,
    agentOptimizationDetailLegacy: `/workspaces/:${P.workspace}/agents/optimizations/:${P.optimizeJobName}`,
    modelCompare: `/workspaces/:${P.workspace}/playground`,
    agentMonitor: `/workspaces/:${P.workspace}/agents/monitor`,
    /** Plugin-owned page; the plugin's internal router owns sub-paths via a `/*` suffix. */
    plugin: `/workspaces/:${P.workspace}/plugin/:${P.pluginName}`,
  },
  models: {
    index: '/models',
    modelChat: `/models/:${P.modelNamespace}/:${P.modelName}/chat`,
  },
} as const;
