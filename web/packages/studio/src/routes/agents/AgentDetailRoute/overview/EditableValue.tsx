// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { Pencil } from '@nemo/icons/icons';
import {
  getAgentsGetAgentQueryKey,
  getAgentsListAgentsQueryKey,
  useAgentsUpdateAgent,
} from '@nemo/sdk/generated/agents/agents';
import type { UpdateAgentRequest } from '@nemo/sdk/generated/agents/schema/UpdateAgentRequest';
import { Block, Button, Flex, Stack } from '@nvidia/foundations-react-core';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, type ReactNode, useState } from 'react';

interface EditableValueProps {
  workspace: string;
  agentName: string;
  label: string;
  value: string;
  children: ReactNode;
  toRequest: (draft: string) => UpdateAgentRequest;
  renderEditor: (draft: string, setDraft: (draft: string) => void, disabled: boolean) => ReactNode;
}

export const EditableValue: FC<EditableValueProps> = ({
  workspace,
  agentName,
  label,
  value,
  children,
  toRequest,
  renderEditor,
}) => {
  const [draft, setDraft] = useState<string | null>(null);
  const toast = useToast();
  const queryClient = useQueryClient();
  const { mutate, isPending } = useAgentsUpdateAgent({
    mutation: {
      onSuccess: async (agent) => {
        const queryKey = getAgentsGetAgentQueryKey(workspace, agentName);
        await queryClient.cancelQueries({ queryKey });
        queryClient.setQueryData(queryKey, agent);
        void queryClient.invalidateQueries({ queryKey: getAgentsListAgentsQueryKey(workspace) });
        setDraft(null);
        toast.success('Agent updated. Existing deployments keep their current config.');
      },
      onError: (error) => toast.error(getErrorMessage(error, 'Could not update the agent')),
    },
  });

  if (draft === null) {
    return (
      <Flex gap="density-xs" align="center" className="group min-w-0">
        <Block className="min-w-0 flex-1">{children}</Block>
        <Button
          kind="tertiary"
          size="small"
          className="shrink-0 opacity-0 focus-visible:opacity-100 group-hover:opacity-100"
          aria-label={`Edit ${label}`}
          onClick={() => setDraft(value)}
        >
          <Pencil className="size-3.5" aria-hidden />
        </Button>
      </Flex>
    );
  }

  return (
    <Stack gap="density-sm" className="min-w-0">
      {renderEditor(draft, setDraft, isPending)}
      <Flex gap="density-xs" justify="end">
        <Button kind="tertiary" size="small" disabled={isPending} onClick={() => setDraft(null)}>
          Cancel
        </Button>
        <Button
          color="brand"
          size="small"
          loading={isPending}
          disabled={isPending || draft === value}
          onClick={() => mutate({ workspace, name: agentName, data: toRequest(draft) })}
        >
          Save
        </Button>
      </Flex>
    </Stack>
  );
};
