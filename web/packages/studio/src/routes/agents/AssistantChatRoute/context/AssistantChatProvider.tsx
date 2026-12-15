// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useToast } from '@nemo/common/src/providers/toast/useToast';
import {
  readStoredActiveSessionId,
  writeStoredActiveSessionId,
} from '@studio/routes/agents/AssistantChatRoute/activeSessionStorage';
import {
  AssistantSessionNotFoundError,
  getAssistantSessionHistory,
} from '@studio/routes/agents/AssistantChatRoute/api';
import {
  AssistantChatContext,
  type AssistantChatLoadStatus,
} from '@studio/routes/agents/AssistantChatRoute/context/useAssistantChatContext';
import { useAssistantChatRuntime } from '@studio/routes/agents/AssistantChatRoute/useAssistantChatRuntime';
import { getAssistantHistoryMessages } from '@studio/routes/agents/AssistantChatRoute/util';
import { type FC, type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useLocation } from 'react-router';

interface AssistantChatProviderProps {
  children: ReactNode;
  workspace: string;
}

/**
 * Owns the single NeMo Assistant chat runtime for a workspace. Mounted above both
 * the full chat route and the top-bar pop-out so an in-flight run (and its
 * thinking / awaiting-input state) survives navigating between them.
 */
export const AssistantChatProvider: FC<AssistantChatProviderProps> = ({ children, workspace }) => {
  const location = useLocation();
  const toast = useToast();
  const [loadStatus, setLoadStatus] = useState<AssistantChatLoadStatus>('idle');
  const requestedSessionIdRef = useRef<string | null>(null);
  // A provider that has unmounted must not publish a late restore into the workspace-scoped
  // storage its successor now owns. Re-arms on remount so StrictMode's double effect is harmless.
  const isMountedRef = useRef(true);
  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  const handleSessionIdChange = useCallback(
    (nextSessionId: string | null) => {
      writeStoredActiveSessionId(workspace, nextSessionId?.trim() || null);
    },
    [workspace]
  );

  const handleError = useCallback((error: Error) => toast.error(error.message), [toast]);

  const chat = useAssistantChatRuntime({
    onError: handleError,
    onSessionIdChange: handleSessionIdChange,
    // Path only: query values can carry data the assistant doesn't need and shouldn't be sent.
    studioPathname: location.pathname,
    workspace,
  });
  const {
    handleReset,
    hasActiveRun,
    isRunning,
    loadSession: applySession,
    sessionId,
    studioNavigationRequest,
  } = chat;
  // The prompt is already in the thread while the user picks between guided navigation and
  // chat, but isRunning stays false until that decision returns.
  const hasActiveSend = isRunning || studioNavigationRequest != null;

  // A send takes over from a restore still in flight. Otherwise the restore's late history
  // response would replace the thread and abort the run the user just started.
  useEffect(() => {
    if (!hasActiveSend) {
      return;
    }
    requestedSessionIdRef.current = null;
    setLoadStatus((status) => (status === 'loading' ? 'idle' : status));
  }, [hasActiveSend]);

  const loadSession = useCallback(
    async (nextSessionId: string, forgetIfMissing = false) => {
      const trimmedSessionId = nextSessionId.trim();
      if (!trimmedSessionId || trimmedSessionId === sessionId) {
        return;
      }

      requestedSessionIdRef.current = trimmedSessionId;
      setLoadStatus('loading');

      try {
        const history = await getAssistantSessionHistory(trimmedSessionId, workspace);
        // Ignore a stale fetch if a newer session was requested meanwhile, or we've unmounted.
        if (!isMountedRef.current || requestedSessionIdRef.current !== trimmedSessionId) {
          return;
        }
        // A send claims the thread synchronously, before isRunning or the navigation request
        // render. Yield to it here so this restore can't replace the thread and cancel it.
        if (hasActiveRun()) {
          requestedSessionIdRef.current = null;
          setLoadStatus('idle');
          return;
        }

        applySession({
          artifacts: history.chat_artifacts,
          messages: getAssistantHistoryMessages(history),
          sessionId: history.session_id,
        });
        setLoadStatus('idle');
      } catch (error: unknown) {
        if (!isMountedRef.current || requestedSessionIdRef.current !== trimmedSessionId) {
          return;
        }
        if (hasActiveRun()) {
          requestedSessionIdRef.current = null;
          setLoadStatus('idle');
          return;
        }
        if (forgetIfMissing && error instanceof AssistantSessionNotFoundError) {
          requestedSessionIdRef.current = null;
          // A send may have stored a different active session while this restore was in
          // flight; only forget the pointer if it is still the session that failed to load.
          if (readStoredActiveSessionId(workspace) === trimmedSessionId) {
            writeStoredActiveSessionId(workspace, null);
          }
          setLoadStatus('idle');
          return;
        }
        setLoadStatus('error');
        toast.error(
          error instanceof Error ? error.message : 'Could not load NeMo Assistant session.'
        );
      }
    },
    [applySession, hasActiveRun, sessionId, toast, workspace]
  );

  // Starting a new chat must cancel any in-flight session load, otherwise a
  // late history response would rehydrate the previous session over the reset.
  const startNewChat = useCallback(() => {
    requestedSessionIdRef.current = null;
    setLoadStatus('idle');
    handleReset();
  }, [handleReset]);

  // Cold start: restore the last active session once on mount so the pop-out
  // (and full chat) reflect it after a hard refresh on any workspace page.
  const hasHydratedRef = useRef(false);
  useEffect(() => {
    if (hasHydratedRef.current) {
      return;
    }
    hasHydratedRef.current = true;

    const storedSessionId = readStoredActiveSessionId(workspace);
    if (storedSessionId) {
      void loadSession(storedSessionId, true);
    }
  }, [loadSession, workspace]);

  // The composer's Reset button calls chat.handleReset directly. Hand consumers a reset that also
  // cancels a pending restore, so it behaves like New chat and the old conversation can't
  // reappear after it.
  const value = useMemo(
    () => ({ chat: { ...chat, handleReset: startNewChat }, loadStatus, loadSession, startNewChat }),
    [chat, loadSession, loadStatus, startNewChat]
  );

  return <AssistantChatContext.Provider value={value}>{children}</AssistantChatContext.Provider>;
};
