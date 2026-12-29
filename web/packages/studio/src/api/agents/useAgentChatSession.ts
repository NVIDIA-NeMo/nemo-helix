// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { unusableChatSessionId } from '@nemo/common/src/components/AssistantChat/describeChatError';
import { AGENT_SESSION_ID_HEADER } from '@nemo/common/src/constants/chat';
import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { handleGenericError, logger, toError } from '@nemo/common/src/utils/logger';
import { agentsCloseSession, agentsCreateSession } from '@nemo/sdk/generated/agents/agent-sessions';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import type { AgentSession } from '@nemo/sdk/generated/agents/schema/AgentSession';
import { isAxiosError, isCancel } from 'axios';
import { useCallback, useEffect, useRef } from 'react';

const CREATE_RETRY_DELAY_MS = 500;
const CREATE_TIMEOUT_MS = 10_000;

export interface AgentChatSession {
  /**
   * Opens the session on first call; resolves without headers when the chat has no session.
   * Rejects with an `AbortError` when the session is reset or its deployment changes meanwhile.
   */
  getSessionHeaders: () => Promise<Record<string, string> | undefined>;
  /** Closes the session; the next send opens a new one. */
  resetSession: () => void;
  /** Resets the session when `error` says the gateway can't use it; reports whether it did. */
  recoverFromError: (error: Error) => boolean;
}

interface SessionHandle {
  closed: boolean;
  opening: Promise<AgentSession | undefined>;
  session?: AgentSession;
}

const isFabricDeployment = (deployment?: AgentDeployment): boolean =>
  deployment?.config?.config_format === FABRIC_CONFIG_FORMAT;

const isTransientCreateFailure = (error: unknown): boolean => {
  if (!isAxiosError(error) || isCancel(error)) {
    return false;
  }
  const status = error.response?.status;
  return status === undefined || status >= 500;
};

const createSession = async (
  workspace: string,
  deploymentId: string,
  isCancelled: () => boolean
): Promise<AgentSession> => {
  const deadline = AbortSignal.timeout(CREATE_TIMEOUT_MS);
  try {
    return await agentsCreateSession(workspace, { deployment_id: deploymentId }, deadline);
  } catch (error) {
    if (!isTransientCreateFailure(error)) {
      throw error;
    }
    await new Promise((resolve) => setTimeout(resolve, CREATE_RETRY_DELAY_MS));
    if (isCancelled()) {
      throw error;
    }
    return agentsCreateSession(workspace, { deployment_id: deploymentId }, deadline);
  }
};

const reportCreateFailure = (error: unknown) => {
  if (isAxiosError(error) && error.response?.status === 403) {
    logger.warn('Agent chat continues without a Platform session: not allowed to create one.');
    return;
  }
  if (isCancel(error)) {
    handleGenericError('Agent chat continues without a Platform session: opening one timed out.');
    return;
  }
  handleGenericError(toError(error));
};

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

const statusAllowsEndedSession = (error: Error): boolean => {
  const status = (error as { status?: unknown }).status;
  return typeof status !== 'number' || status === 404 || status === 409;
};

const openSession = (workspace: string, deploymentId: string): SessionHandle => {
  const handle: SessionHandle = { closed: false, opening: Promise.resolve(undefined) };
  handle.opening = (async () => {
    try {
      handle.session = await createSession(workspace, deploymentId, () => handle.closed);
      if (handle.closed) {
        void closeQuietly(workspace, handle.session);
      }
      return handle.session;
    } catch (error) {
      if (!handle.closed) {
        reportCreateFailure(error);
      }
      return undefined;
    }
  })();
  return handle;
};

/** Opened by the first send, so a chat nobody uses leaves no session; a failed create retries on Reset. */
export function useAgentChatSession(
  workspace: string,
  deployment?: AgentDeployment
): AgentChatSession {
  const deploymentId = isFabricDeployment(deployment) ? deployment?.id : undefined;
  const handleRef = useRef<SessionHandle | undefined>(undefined);

  const resetSession = useCallback(() => {
    const handle = handleRef.current;
    handleRef.current = undefined;
    if (!handle) {
      return;
    }
    handle.closed = true;
    if (handle.session) {
      void closeQuietly(workspace, handle.session);
    }
  }, [workspace]);

  useEffect(() => resetSession, [resetSession, deploymentId]);

  const getSessionHeaders = useCallback(async () => {
    if (!deploymentId) {
      return undefined;
    }
    const handle = (handleRef.current ??= openSession(workspace, deploymentId));
    const session = await handle.opening;
    if (handle.closed) {
      throw new DOMException('The chat session closed before the message was sent.', 'AbortError');
    }
    const headerValue = session?.session_uuid || session?.id;
    return headerValue ? { [AGENT_SESSION_ID_HEADER]: headerValue } : undefined;
  }, [workspace, deploymentId]);

  const recoverFromError = useCallback(
    (error: Error) => {
      const sessionEntityId = handleRef.current?.session?.id;
      if (!sessionEntityId || !statusAllowsEndedSession(error)) {
        return false;
      }
      if (unusableChatSessionId(error.message) !== sessionEntityId) {
        return false;
      }
      resetSession();
      return true;
    },
    [resetSession]
  );

  return { getSessionHeaders, resetSession, recoverFromError };
}
