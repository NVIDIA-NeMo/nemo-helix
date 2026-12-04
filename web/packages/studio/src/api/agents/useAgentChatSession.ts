// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { handleGenericError } from '@nemo/common/src/utils/logger';
import { agentsCloseSession, agentsCreateSession } from '@nemo/sdk/generated/agents/agent-sessions';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import type { AgentSession } from '@nemo/sdk/generated/agents/schema/AgentSession';
import { useCallback, useEffect, useMemo, useState } from 'react';

/** Mirrors `SESSION_ID_HEADER` in the nemo-agents plugin's `session_protocol.py`. */
const SESSION_ID_HEADER = 'X-Nemo-Session-Id';

export interface AgentChatSession {
  extraHeaders?: Record<string, string>;
  isPending: boolean;
  resetSession: () => void;
  /** Recreates the session when `error` is the gateway rejecting it; reports whether it did. */
  recoverFromError: (error: Error) => boolean;
}

const isFabricDeployment = (deployment?: AgentDeployment): boolean =>
  deployment?.config?.config_format === FABRIC_CONFIG_FORMAT;

const closeQuietly = async (workspace: string, session: AgentSession): Promise<void> => {
  if (!session.name) {
    return;
  }
  try {
    await agentsCloseSession(workspace, session.name);
  } catch {
    // The idle sweep reclaims it.
  }
};

/** Created eagerly: a message sent before a session exists is the case this prevents. */
export function useAgentChatSession(
  workspace: string,
  deployment?: AgentDeployment
): AgentChatSession {
  const deploymentId = isFabricDeployment(deployment) ? deployment?.id : undefined;
  const [generation, setGeneration] = useState(0);
  const [session, setSession] = useState<AgentSession>();
  const [isPending, setIsPending] = useState(false);

  useEffect(() => {
    setSession(undefined);
    if (!deploymentId) {
      setIsPending(false);
      return;
    }

    let cancelled = false;
    let created: AgentSession | undefined;
    setIsPending(true);

    void (async () => {
      try {
        const opened = await agentsCreateSession(workspace, { deployment_id: deploymentId });
        created = opened;
        if (cancelled) {
          void closeQuietly(workspace, opened);
          return;
        }
        setSession(opened);
      } catch (error) {
        // Chat still works unsessioned.
        handleGenericError(error instanceof Error ? error : new Error(String(error)));
      } finally {
        if (!cancelled) {
          setIsPending(false);
        }
      }
    })();

    return () => {
      cancelled = true;
      if (created) {
        void closeQuietly(workspace, created);
      }
    };
  }, [workspace, deploymentId, generation]);

  const headerValue = session?.session_uuid || session?.id;
  const extraHeaders = useMemo(
    () => (headerValue ? { [SESSION_ID_HEADER]: headerValue } : undefined),
    [headerValue]
  );

  const resetSession = useCallback(() => setGeneration((value) => value + 1), []);

  // Gateway rejections name the entity id, not the UUID we send.
  const sessionEntityId = session?.id;
  const recoverFromError = useCallback(
    (error: Error) => {
      if (!sessionEntityId || !error.message.includes(`Session ID '${sessionEntityId}'`)) {
        return false;
      }
      resetSession();
      return true;
    },
    [resetSession, sessionEntityId]
  );

  return { extraHeaders, isPending, resetSession, recoverFromError };
}
