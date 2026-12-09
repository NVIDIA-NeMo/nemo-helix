// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isNotFoundError } from '@nemo/common/src/api/common/utils';
import { agentsGetAgent, getAgentsGetAgentQueryKey } from '@nemo/sdk/generated/agents/agents';
import { useQueries } from '@tanstack/react-query';

export interface RegisteredAgentNames {
  registered: readonly string[];
  allAnswered: boolean;
}

export const useRegisteredAgentNames = (
  workspace: string,
  names: readonly string[],
  enabled: boolean
): RegisteredAgentNames => {
  const lookups = useQueries({
    queries: names.map((name) => ({
      queryKey: getAgentsGetAgentQueryKey(workspace, name),
      queryFn: () => agentsGetAgent(workspace, name),
      enabled: enabled && !!workspace,
      retry: false,
    })),
  });

  return {
    registered: names.filter((_, index) => lookups[index]?.isSuccess),
    allAnswered: lookups.every((lookup) => lookup.isSuccess || isNotFoundError(lookup.error)),
  };
};
