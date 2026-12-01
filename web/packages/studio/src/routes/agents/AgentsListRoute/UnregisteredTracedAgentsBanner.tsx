// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import {
  agentsRegisterAgent,
  getAgentsGetAgentQueryKey,
  getAgentsListAgentsQueryKey,
} from '@nemo/sdk/generated/agents/agents';
import { Banner, Button } from '@nvidia/foundations-react-core';
import { tracedAgentRegistration } from '@studio/routes/agents/AgentsListRoute/tracedAgentRegistration';
import { useTraceAgentNames } from '@studio/routes/agents/AgentsListRoute/useTraceAgentNames';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { type FC, useState } from 'react';

interface UnregisteredTracedAgentsBannerProps {
  readonly workspace: string;
}

const describeAgents = (names: readonly string[]): string =>
  names.length === 1
    ? `${names[0]} is sending traces but isn't registered.`
    : `${names.length} agents are sending traces but aren't registered: ${names.join(', ')}.`;

export const UnregisteredTracedAgentsBanner: FC<UnregisteredTracedAgentsBannerProps> = ({
  workspace,
}) => {
  const toast = useToast();
  const queryClient = useQueryClient();
  const [dismissed, setDismissed] = useState(false);
  const { names, latestVersions } = useTraceAgentNames(workspace, !dismissed);

  const { mutate: registerAll, isPending } = useMutation({
    mutationFn: (toRegister: readonly string[]) =>
      Promise.allSettled(
        toRegister.map((name) =>
          agentsRegisterAgent(workspace, tracedAgentRegistration(name, latestVersions.get(name)))
        )
      ),
    onSuccess: (results, toRegister) => {
      const registered = toRegister.filter((_, index) => results[index]?.status === 'fulfilled');
      const failure = results.find((result) => result.status === 'rejected');
      if (registered.length > 0) {
        toast.success(
          registered.length === 1
            ? `Agent "${registered[0]}" registered`
            : `${registered.length} agents registered`
        );
      }
      if (failure) {
        toast.error(getErrorMessage(failure.reason as Error) || 'Failed to register agent');
      }
      void queryClient.invalidateQueries({ queryKey: getAgentsListAgentsQueryKey(workspace) });
      for (const name of registered) {
        void queryClient.invalidateQueries({
          queryKey: getAgentsGetAgentQueryKey(workspace, name),
        });
      }
    },
  });

  if (dismissed || names.length === 0) {
    return null;
  }

  return (
    <Banner
      kind="inline"
      status="info"
      onClose={() => setDismissed(true)}
      attributes={{ BannerCloseButton: { 'aria-label': 'Dismiss' } }}
      slotActions={
        <Button
          kind="secondary"
          size="small"
          disabled={isPending}
          onClick={() => registerAll(names)}
        >
          {names.length === 1 ? 'Register' : 'Register all'}
        </Button>
      }
    >
      {describeAgents(names)}
    </Banner>
  );
};
