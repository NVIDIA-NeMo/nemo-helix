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

import { readEnv } from '@nemo/sdk/src/utils/runtimeConfig';
import { resolveBrowserBaseUrl } from '@nemo/sdk/src/utils/url';

/**
 * A setting's value, lowercased: the deployment's runtime config when it sets
 * one, else the build env (see @nemo/sdk/src/utils/runtimeConfig).
 * @param envVarKey - The setting's name, e.g. VITE_PLATFORM_BASE_URL.
 */
const getEnvVar = (envVarKey: string) => readEnv(envVarKey)?.toLowerCase();

export const PLATFORM_BASE_URL = resolveBrowserBaseUrl(getEnvVar('VITE_PLATFORM_BASE_URL'));
