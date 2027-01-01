// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isNotFoundError } from '@nemo/common/src/api/common/utils';
import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import { useFilesRetrieveFileset } from '@nemo/sdk/generated/platform/files';
import type { FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { type FilesetRef, parseFilesetRef } from '@studio/hooks/useModelLineage';
import { agentSpecFilesetName } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/utils';

export interface AgentFileset {
  ref: FilesetRef | null;
  fileset?: FilesetOutput;
  isPending: boolean;
  isMissing: boolean;
}

export const useAgentFileset = (workspace: string, agent: Agent | undefined): AgentFileset => {
  const fallback = agent?.name && agentSpecFilesetName(agent.name);
  const ref = parseFilesetRef(agent?.reference?.fileset || fallback, workspace);
  const { data, error, isLoading } = useFilesRetrieveFileset(
    ref?.workspace ?? '',
    ref?.name ?? '',
    {
      query: {
        enabled: Boolean(ref),
        retry: (failureCount, failure) => !isNotFoundError(failure) && failureCount < 3,
      },
    }
  );

  return {
    ref,
    fileset: data,
    isPending: !agent || isLoading,
    isMissing: isNotFoundError(error),
  };
};
