/*
 * SPDX-FileCopyrightText: Copyright (c) 2024 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * NVIDIA CORPORATION, its affiliates and licensors retain all intellectual
 * property and proprietary rights in and to this material, related
 * documentation and any modifications thereto. Any use, reproduction,
 * disclosure or distribution of this material and related documentation
 * without an express license agreement from NVIDIA CORPORATION or
 * its affiliates is strictly prohibited.
 */

import {
  booleanFlag,
  type FlagDescriptor,
  previewFlag,
} from '@studio/constants/featureFlags/utils';
import type { z } from 'zod';

// ============================================================================
// FEATURE FLAGS CONFIGURATION
// ============================================================================
//
// This file defines feature flags for the application. Flags are read from
// the deployment's settings at runtime and parsed into type-safe values: in a
// deployed Studio, the runtime config the Studio service writes into
// index.html; in development, the Vite env files.
//
// During development, edit `.env.dev.local` and the dev server will restart.
//
// ## Adding a new flag:
//
// 1. Add the env var to your .env file:
//    VITE_FF_MY_NEW_FLAG=true
//
// 2. Add the flag definition to `flagDefinitions` below:
//    myNewFlag: booleanFlag('VITE_FF_MY_NEW_FLAG', false),
//
// 3. Add the flag to `services/studio/src/nhx/studio/env_mappings.py`, so
//    `studio.feature_flags.my_new_flag` reaches a deployed Studio. Example:
//    EnvMapping(key="VITE_FF_MY_NEW_FLAG", config_path="studio.feature_flags.my_new_flag", default="false"),
//
// 4. Use it in your code:
//    import { featureFlags } from '@studio/constants/featureFlags';
//    if (featureFlags.myNewFlag) { ... }
//
// Steps 2-3 are enforced by `registryParity.test.ts`.
//
// ## Removing a flag:
//
// 1. Remove all usage from the codebase
// 2. Remove from `flagDefinitions` below
// 3. Remove from `env_mappings.py` and the .env samples
//
// ## Naming conventions:
//
// - Env var: VITE_FF_<SCREAMING_SNAKE_CASE>  (prefix distinguishes from other config)
// - Config key: camelCase
//
// ============================================================================

// --- Flag definitions ---
// Add new flags here. Each flag maps an env var to a typed value.

export const flagDefinitions = {
  agentContainerDeploymentsEnabled: booleanFlag(
    'VITE_FF_AGENT_CONTAINER_DEPLOYMENTS_ENABLED',
    true
  ),
  agentOptimizationsEnabled: booleanFlag('VITE_FF_AGENT_OPTIMIZATIONS_ENABLED', true),
  agentOptimizationFormEnabled: booleanFlag('VITE_FF_AGENT_OPTIMIZATION_FORM_ENABLED', true),
  anonymizerEnabled: booleanFlag('VITE_FF_ANONYMIZER_ENABLED', true),
  assistantStudioEnabled: previewFlag('VITE_FF_ASSISTANT_STUDIO_ENABLED', false),
  commandPaletteEnabled: booleanFlag('VITE_FF_COMMAND_PALETTE_ENABLED', false),
  customizerEnabled: previewFlag('VITE_FF_CUSTOMIZER_ENABLED', true),
  dashboardSandboxEnabled: previewFlag('VITE_FF_DASHBOARD_SANDBOX_ENABLED', true),
  dataViewLayoutToggleEnabled: booleanFlag('VITE_FF_DATA_VIEW_LAYOUT_TOGGLE_ENABLED', false),
  evalsBenchmarksEnabled: previewFlag('VITE_FF_EVALS_BENCHMARKS_ENABLED', false),
  evalsEnabled: previewFlag('VITE_FF_EVALS_ENABLED', true),
  experiment: previewFlag('VITE_FF_EXPERIMENT', true),
  flagOverridesEnabled: booleanFlag('VITE_FF_FLAG_OVERRIDES_ENABLED', false),
  gitAgentsEnabled: booleanFlag('VITE_FF_GIT_AGENTS_ENABLED', false),
  guardrailsEnabled: previewFlag('VITE_FF_GUARDRAILS_ENABLED'),
  intakeEnabled: previewFlag('VITE_FF_INTAKE_ENABLED', true),
  membersEnabled: previewFlag('VITE_FF_MEMBERS_ENABLED', true),
  modelDetailsEnabled: previewFlag('VITE_FF_MODEL_DETAILS_ENABLED'),
  modelEvaluationFormEnabled: previewFlag('VITE_FF_MODEL_EVALUATION_FORM_ENABLED', true),
  monitorEnabled: previewFlag('VITE_FF_MONITOR_ENABLED'),
  optimizerEnabled: previewFlag('VITE_FF_OPTIMIZER_ENABLED', true),
  personaTestSetsEnabled: booleanFlag('VITE_FF_PERSONA_TEST_SETS_ENABLED', false),
  tasksetsEnabled: previewFlag('VITE_FF_TASKSETS_ENABLED'),
} as const;

// --- Types ---

type FlagDefinitions = typeof flagDefinitions;

export type FeatureFlags = {
  [K in keyof FlagDefinitions]: FlagDefinitions[K] extends FlagDescriptor
    ? z.infer<FlagDefinitions[K]['schema']>
    : never;
};
