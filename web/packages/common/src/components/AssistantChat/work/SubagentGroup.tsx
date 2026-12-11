// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useAuiState } from '@assistant-ui/react';
import {
  countGroupToolCalls,
  getWorkGroupLabel,
} from '@nemo/common/src/components/AssistantChat/work/workParts';
import { WORK_ICON_SIZE, WorkStep } from '@nemo/common/src/components/AssistantChat/work/WorkStep';
import { Robot } from '@nemo/icons/icons';
import { Stack } from '@nvidia/foundations-react-core';
import { type ReactNode, useState } from 'react';

interface SubagentGroupProps {
  readonly agent: string;
  readonly children: ReactNode;
  readonly indices: readonly number[];
}

export const SubagentGroup = ({ agent, children, indices }: SubagentGroupProps) => {
  const [userOpen, setUserOpen] = useState<boolean>();
  const active = useAuiState(
    ({ message }) =>
      message.status?.type === 'running' &&
      indices.some((index) => {
        const part = message.parts[index];
        return part?.type === 'tool-call' && part.result === undefined;
      })
  );
  const toolCallCount = useAuiState(({ message }) => countGroupToolCalls(message.parts, indices));

  return (
    <WorkStep
      contentClassName="pb-0"
      data-testid="assistant-work-subagent"
      icon={<Robot size={WORK_ICON_SIZE} />}
      onOpenChange={setUserOpen}
      open={userOpen ?? active}
      title={`${agent} · ${getWorkGroupLabel({ active, toolCallCount })}`}
    >
      <Stack className="ml-density-sm border-l border-base pl-density-md">{children}</Stack>
    </WorkStep>
  );
};
