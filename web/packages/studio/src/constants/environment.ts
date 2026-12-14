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

import { readBaseUrl, readEnv, readPageEnv } from '@nemo/runtime-config';
import { resolveBrowserBaseUrl, trimTrailingSlashes } from '@nemo/sdk/src/utils/url';
import { featureFlags } from '@studio/constants/featureFlags';

/**
 * A setting's value: the deployment's runtime config when it sets one, else
 * the build env (see @nemo/runtime-config).
 * @param envVarKey - The setting's name, e.g. VITE_PLATFORM_BASE_URL.
 */
const getEnvVar = (envVarKey: string) => readEnv(envVarKey) as string;

export const BASE_URL = readBaseUrl();

// Platform base URL — single endpoint for all microservices
export const PLATFORM_BASE_URL = resolveBrowserBaseUrl(readPageEnv('VITE_PLATFORM_BASE_URL'));

export const isSelfManagedRuntime = (runtime: string | undefined): boolean =>
  runtime?.toLowerCase() !== 'kubernetes';

export const IS_SELF_MANAGED_PLATFORM = isSelfManagedRuntime(getEnvVar('VITE_PLATFORM_RUNTIME'));

// Vars to indicate whether certain microservices should be turned off, to
// distinguish that logic from code that calls the URL itself
export const AGENT_CONTAINER_DEPLOYMENTS_ENABLED =
  featureFlags.agentContainerDeploymentsEnabled !== false;
export const AGENT_OPTIMIZATIONS_ENABLED = featureFlags.agentOptimizationsEnabled !== false;
export const AGENT_OPTIMIZATION_FORM_ENABLED = featureFlags.agentOptimizationFormEnabled !== false;
export const ANONYMIZER_ENABLED = featureFlags.anonymizerEnabled !== false;
export const COMMAND_PALETTE_ENABLED = featureFlags.commandPaletteEnabled === true;
export const ASSISTANT_STUDIO_ENABLED = featureFlags.assistantStudioEnabled !== false;
export const CUSTOMIZER_ENABLED = featureFlags.customizerEnabled !== false;
export const DASHBOARD_SANDBOX_ENABLED = featureFlags.dashboardSandboxEnabled !== false;
// The /dashboard route is reachable if either variant behind it is enabled — kept as one derived
// constant so the two flags can't drift out of sync across the route table, the side-nav
// link, and the default-landing redirect (each of which needs this exact condition).
export const DASHBOARD_ROUTE_ENABLED = ASSISTANT_STUDIO_ENABLED || DASHBOARD_SANDBOX_ENABLED;
export const DATA_VIEW_LAYOUT_TOGGLE_ENABLED = featureFlags.dataViewLayoutToggleEnabled === true;
export const EVALS_ENABLED = featureFlags.evalsEnabled !== false;
export const EVALS_BENCHMARKS_ENABLED = featureFlags.evalsBenchmarksEnabled !== false;
export const EXPERIMENT_ENABLED = featureFlags.experiment !== false;
export const INTAKE_ENABLED = featureFlags.intakeEnabled !== false;
export const MEMBERS_ENABLED = featureFlags.membersEnabled !== false;
export const MODEL_DETAILS_ENABLED = featureFlags.modelDetailsEnabled !== false;
export const MODEL_EVALUATION_FORM_ENABLED = featureFlags.modelEvaluationFormEnabled !== false;
export const MONITOR_ENABLED = featureFlags.monitorEnabled !== false;
export const OPTIMIZER_ENABLED = featureFlags.optimizerEnabled !== false;
export const TASKSETS_ENABLED = featureFlags.tasksetsEnabled !== false;
export const GUARDRAILS_ENABLED = featureFlags.guardrailsEnabled !== false;
export const VIRTUAL_MODELS_ROUTE_ENABLED = GUARDRAILS_ENABLED || AGENT_OPTIMIZATIONS_ENABLED;
export const FLAG_OVERRIDES_ENABLED = featureFlags.flagOverridesEnabled === true;

// The platform's NEMO_DEFAULT_MODEL, as a `workspace/name` model reference; empty when unset.
export const DEFAULT_MODEL = getEnvVar('VITE_DEFAULT_MODEL') ?? '';

// Vars used by OpenTelemetry
export const TELEMETRY_ENABLED = getEnvVar('VITE_TELEMETRY_ENABLED')?.toLowerCase() === 'true';
const normalizedBaseUrl = trimTrailingSlashes(BASE_URL);
export const OTEL_PROXY_URL = `${normalizedBaseUrl}/telemetry`;
// Names the Studio build the server is serving (services/studio/src/nhx/studio/static_files.py).
export const STUDIO_VERSION_URL = `${normalizedBaseUrl}/version.json`;
export const OTEL_SERVICE_NAME = getEnvVar('VITE_OTEL_SERVICE_NAME');

export const isLocalDevelopmentEnv = getEnvVar('VITE_IS_LOC_ENV')?.toLowerCase() === 'true';
export const REACT_QUERY_DEVTOOLS_ENABLED =
  getEnvVar('VITE_REACT_QUERY_DEVTOOLS_ENABLED')?.toLowerCase() === 'true';

// Vars used by the oidc provider
export const AUTH_CLIENT_ID = getEnvVar('VITE_AUTH_CLIENT_ID');
export const AUTH_AUTHORITY = getEnvVar('VITE_AUTH_AUTHORITY');
export const AUTH_BEARER_TOKEN_SOURCE = getEnvVar('VITE_AUTH_BEARER_TOKEN_SOURCE');
export const AUTH_SCOPES = getEnvVar('VITE_AUTH_SCOPES');
export const AUTH_SCOPE_PREFIX = getEnvVar('VITE_AUTH_SCOPE_PREFIX');

export const VERSION_SHA = getEnvVar('VITE_VERSION_SHA');
// The build this page loaded: a hash of its index.html, written in by the Studio service. Unset on
// the Vite dev server and in tests, which turns the new-version check off.
export const BUILD_ID: string | undefined = readEnv('VITE_BUILD_ID') || undefined;
