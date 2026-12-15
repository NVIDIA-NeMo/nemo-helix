// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getAssistantStatus,
  getAssistantStatusQueryKey,
} from '@studio/routes/agents/AssistantChatRoute/api';
import { useQuery } from '@tanstack/react-query';
import type { FC, ReactNode } from 'react';

interface AssistantAvailabilityGateProps {
  workspace: string;
  children: ReactNode;
}

/**
 * Renders `children` only once the Studio service confirms the NeMo Assistant agent has a
 * running deployment in `workspace`.
 *
 * Hidden while the check is loading, when it fails, and when the agent is not running, so the
 * launcher never invites a chat that cannot be answered. The check runs once per workspace per
 * page load; it is not refetched on focus or on an interval. Unmounting `children` also
 * closes the chat panel. Chat state lives in the provider above this gate, so it is still
 * there when the assistant comes back.
 */
export const AssistantAvailabilityGate: FC<AssistantAvailabilityGateProps> = ({
  workspace,
  children,
}) => {
  const { data: available } = useQuery({
    queryKey: getAssistantStatusQueryKey(workspace),
    queryFn: () => getAssistantStatus(workspace),
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    retry: false,
  });

  return available === true ? <>{children}</> : null;
};
