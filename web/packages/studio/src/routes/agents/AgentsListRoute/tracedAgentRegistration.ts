// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { RegisterAgentRequest } from '@nemo/sdk/generated/agents/schema/RegisterAgentRequest';

export const TRACED_AGENT_DESCRIPTION = 'Registered from traces. Add a configuration to deploy it.';

// Mirrors the platform's label value rule; an invalid value would reject the whole registration.
const LABEL_VALUE_PATTERN = /^[A-Za-z0-9]([A-Za-z0-9_./-]{0,251}[A-Za-z0-9])?$/;

export const tracedAgentRegistration = (name: string, version?: string): RegisterAgentRequest => ({
  name,
  description: TRACED_AGENT_DESCRIPTION,
  labels: {
    source: 'traces',
    ...(version && LABEL_VALUE_PATTERN.test(version) ? { 'agent-version': version } : {}),
  },
  config: {},
});
