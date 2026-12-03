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

import { readAllEnv } from '@nemo/sdk/src/utils/runtimeConfig';
import { flagDefinitions, type FeatureFlags } from '@studio/constants/featureFlags/featureFlags';
import { readFlagOverrides } from '@studio/constants/featureFlags/overrides';
import { parseFlags } from '@studio/constants/featureFlags/utils';

// --- Parse cascade ---

// The deployment's settings (its runtime config over the build env).
const env = readAllEnv();

// Pass 1: the deployment's settings alone. This is also the only source consulted
// for `flagOverridesEnabled` — if the gate were readable from the localStorage
// override blob, anyone could set it to `true` in production and unlock every
// other flag, which would defeat the point of making it server-controlled.
const baseFlags = parseFlags<FeatureFlags>(flagDefinitions, env);

/**
 * Flag values with no override applied — what the deployment ships, and what
 * clearing an override returns to. Exported for the override panel.
 */
export const flagDefaults: FeatureFlags = baseFlags;

const overridesEnabled = baseFlags.flagOverridesEnabled;

// --- Exports ---

/**
 * Parsed feature flags. Access flags as typed properties.
 *
 * Values come from the deployment's settings, optionally overlaid with local
 * overrides from localStorage when the deployment enables them. Overrides are
 * read once here, at module load, so changing them requires a page reload.
 *
 * @example
 * import { featureFlags } from '@studio/constants/featureFlags';
 *
 * if (featureFlags.experimentalChat) {
 *   // render experimental chat UI
 * }
 */
export const featureFlags: FeatureFlags = overridesEnabled
  ? parseFlags<FeatureFlags>(flagDefinitions, {
      ...env,
      ...readFlagOverrides(flagDefinitions),
    })
  : baseFlags;
