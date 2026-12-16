// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import { useAgentsGetEnvironmentSpec } from '@nemo/sdk/generated/agents/agent-environment-specs';
import { useAgentsGetEnvironment } from '@nemo/sdk/generated/agents/agent-environments';
import { useAgentsGetAgent } from '@nemo/sdk/generated/agents/agents';
import { unboundMcpEnvReferences } from '@studio/api/agents/agentEnvironment';

/** MCP env vars the agent reads that the chosen environment leaves unset; empty until both load. */
export const useUnboundMcpEnv = (
  workspace: string,
  { enabled, agent, environment }: { enabled: boolean; agent: string; environment: string }
): string[] => {
  const { data: environmentDetails, isLoading: isEnvironmentLoading } = useAgentsGetEnvironment(
    workspace,
    environment,
    { query: { enabled: enabled && !!environment } }
  );
  const specField = environmentDetails?.environment_spec;
  const specWorkspace = environmentDetails?.workspace ?? workspace;
  const specRef =
    typeof specField === 'string'
      ? getPartsFromReference(specField.includes('/') ? specField : `${specWorkspace}/${specField}`)
      : undefined;
  const { data: agentDetails } = useAgentsGetAgent(workspace, agent, {
    query: { enabled: enabled && !!agent },
  });
  const { data: fetchedSpec, isLoading: isSpecLoading } = useAgentsGetEnvironmentSpec(
    specRef?.workspace ?? '',
    specRef?.name ?? '',
    { query: { enabled: enabled && !!specRef } }
  );
  if (!enabled || !agentDetails || isEnvironmentLoading || isSpecLoading) {
    return [];
  }
  const spec = typeof specField === 'object' ? specField : fetchedSpec;
  return unboundMcpEnvReferences(agentDetails.config, spec);
};
