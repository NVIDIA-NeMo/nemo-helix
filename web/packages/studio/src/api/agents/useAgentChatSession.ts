// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { unusableChatSessionId } from '@nemo/common/src/components/AssistantChat/describeChatError';
import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { handleGenericError, logger, toError } from '@nemo/common/src/utils/logger';
import { agentsCloseSession, agentsCreateSession } from '@nemo/sdk/generated/agents/agent-sessions';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import type { AgentSession } from '@nemo/sdk/generated/agents/schema/AgentSession';
import { isAxiosError, isCancel } from 'axios';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

/** Mirrors `SESSION_ID_HEADER` in the nemo-agents plugin's `session_protocol.py`. */
const SESSION_ID_HEADER = 'X-Nemo-Session-Id';

const CREATE_RETRY_DELAY_MS = 500;
const CREATE_TIMEOUT_MS = 10_000;

export interface AgentChatSession {
  extraHeaders?: Record<string, string>;
  isPending: boolean;
  resetSession: () => void;
  /** Recreates the session when `error` says the gateway can't use it; reports whether it did. */
  recoverFromError: (error: Error) => boolean;
}

interface OpenedSession {
  key: string;
  session: AgentSession;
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

/** Opened eagerly; a failed create retries on Reset or remount, since a send can't wait for it. */
export function useAgentChatSession(
  workspace: string,
  deployment?: AgentDeployment
): AgentChatSession {
  const deploymentId = isFabricDeployment(deployment) ? deployment?.id : undefined;
  const [generation, setGeneration] = useState(0);
  const key = deploymentId ? `${workspace}/${deploymentId}/${generation}` : undefined;
  const [opened, setOpened] = useState<OpenedSession>();
  const [failedKey, setFailedKey] = useState<string>();

  useEffect(() => {
    if (!key || !deploymentId) {
      return;
    }

    let cancelled = false;
    let created: AgentSession | undefined;

    void (async () => {
      try {
        const session = await createSession(workspace, deploymentId, () => cancelled);
        created = session;
        if (cancelled) {
          void closeQuietly(workspace, session);
          return;
        }
        setOpened({ key, session });
      } catch (error) {
        if (!cancelled) {
          reportCreateFailure(error);
          setFailedKey(key);
        }
      }
    })();

    return () => {
      cancelled = true;
      setOpened((current) => {
        if (current?.key === key) {
          return undefined;
        }
        return current;
      });
      setFailedKey((current) => {
        if (current === key) {
          return undefined;
        }
        return current;
      });
      if (created) {
        void closeQuietly(workspace, created);
      }
    };
  }, [key, workspace, deploymentId]);

  const session = key && opened?.key === key ? opened.session : undefined;
  const isPending = Boolean(key) && !session && failedKey !== key;

  const headerValue = session?.session_uuid || session?.id;
  const extraHeaders = useMemo(() => {
    if (!headerValue) {
      return undefined;
    }
    return { [SESSION_ID_HEADER]: headerValue };
  }, [headerValue]);

  const resetSession = useCallback(() => setGeneration((value) => value + 1), []);

  // Gateway rejections name the entity id, not the UUID we send.
  const currentSessionEntityId = useRef<string | undefined>(undefined);
  useEffect(() => {
    currentSessionEntityId.current = session?.id;
  }, [session?.id]);

  const recoverFromError = useCallback(
    (error: Error) => {
      const sessionEntityId = currentSessionEntityId.current;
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

  return { extraHeaders, isPending, resetSession, recoverFromError };
}
