// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getAssistantStatus,
  getAssistantStatusQueryKey,
} from '@studio/routes/agents/AssistantChatRoute/api';
import { useQuery } from '@tanstack/react-query';
import type { FC, ReactNode } from 'react';

// How often to re-check while the assistant isn't confirmed available.
const RECHECK_INTERVAL_MS = 60_000;

interface AssistantAvailabilityGateProps {
  workspace: string;
  children: ReactNode;
}

/**
 * Renders `children` only once the Studio service confirms the NeMo Assistant agent has a
 * running deployment in `workspace`.
 *
 * Hidden while the check is loading, when it fails, and when the agent is not running, so the
 * launcher never invites a chat that cannot be answered. A confirmed "running" answer is kept
 * for the page's lifetime, even across workspace switches. Anything else (not running yet, or a transient error) is re-checked
 * every minute, so a blip at load or a deployment that comes up later still shows the launcher.
 * It is never refetched on focus. Unmounting `children` also closes the chat panel. Chat state
 * lives in the provider above this gate, so it is still there when the assistant comes back.
 */
export const AssistantAvailabilityGate: FC<AssistantAvailabilityGateProps> = ({
  workspace,
  children,
}) => {
  const { data: available } = useQuery({
    queryKey: getAssistantStatusQueryKey(workspace),
    queryFn: () => getAssistantStatus(workspace),
    // The gate unmounts when the workspace changes; keep the answer so coming back doesn't re-ask.
    gcTime: Infinity,
    staleTime: (query) => (query.state.data === true ? Infinity : RECHECK_INTERVAL_MS),
    refetchInterval: (query) => (query.state.data === true ? false : RECHECK_INTERVAL_MS),
    refetchOnWindowFocus: false,
    retry: false,
  });

  return available === true ? <>{children}</> : null;
};
