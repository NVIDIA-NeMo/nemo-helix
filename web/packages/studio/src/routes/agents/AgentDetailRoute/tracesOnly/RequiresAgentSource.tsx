// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentDetailTab } from '@studio/routes/agents/AgentDetailRoute/tabs';
import { tracesOnlyReason } from '@studio/routes/agents/AgentDetailRoute/tracesOnly/tracesOnly';
import { TracesOnlyEmptyState } from '@studio/routes/agents/AgentDetailRoute/tracesOnly/TracesOnlyEmptyState';
import type { FC, ReactNode } from 'react';

interface RequiresAgentSourceProps {
  tab: AgentDetailTab;
  isTracesOnly: boolean;
  onCompleteRegistration: () => void;
  children: ReactNode;
}

export const RequiresAgentSource: FC<RequiresAgentSourceProps> = ({
  tab,
  isTracesOnly,
  onCompleteRegistration,
  children,
}) => {
  const reason = isTracesOnly ? tracesOnlyReason(tab) : undefined;
  if (!reason) {
    return children;
  }
  return <TracesOnlyEmptyState reason={reason} onCompleteRegistration={onCompleteRegistration} />;
};
