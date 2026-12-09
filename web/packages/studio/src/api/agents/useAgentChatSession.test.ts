// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { handleGenericError, logger } from '@nemo/common/src/utils/logger';
import { agentsCreateSession } from '@nemo/sdk/generated/agents/agent-sessions';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { useAgentChatSession } from '@studio/api/agents/useAgentChatSession';
import { mockAgentSessions } from '@studio/tests/util/mockAgentSessions';
import { act, renderHook, waitFor } from '@testing-library/react';

vi.mock('@nemo/common/src/utils/logger', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/common/src/utils/logger')>()),
  handleGenericError: vi.fn(),
  logger: { debug: vi.fn(), error: vi.fn(), info: vi.fn(), warn: vi.fn() },
}));

vi.mock('@nemo/sdk/generated/agents/agent-sessions', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@nemo/sdk/generated/agents/agent-sessions')>();
  return { ...actual, agentsCreateSession: vi.fn(actual.agentsCreateSession) };
});

const deployment = (id = 'deployment-1', configFormat = FABRIC_CONFIG_FORMAT): AgentDeployment => ({
  id,
  entity_id: id,
  name: `calc-${id}`,
  workspace: 'ws',
  config: { config_format: configFormat },
  auth_context: null,
  created_at: '2026-01-01T00:00:00Z',
  created_by: 'studio-user',
  updated_at: '2026-01-01T00:00:00Z',
  updated_by: 'studio-user',
  parent: '',
  db_version: 1,
});

const gatewayError = (status: number, detail: string) =>
  Object.assign(new Error(`${status} ${detail}`), { status });

const renderSession = (initial: AgentDeployment = deployment()) =>
  renderHook(({ target }: { target?: AgentDeployment }) => useAgentChatSession('ws', target), {
    initialProps: { target: initial },
  });

const stallCreateUntilTimeout = () => {
  const deadline = new AbortController();
  const timeout = vi.spyOn(AbortSignal, 'timeout').mockReturnValue(deadline.signal);
  const expire = () => deadline.abort(new DOMException('The operation timed out.', 'TimeoutError'));
  return { expire, timeout };
};

afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('useAgentChatSession', () => {
  it('stays pending until the session opens, then sends its UUID as a header', async () => {
    const requests = mockAgentSessions();
    const { result } = renderSession();

    expect(result.current.isPending).toBe(true);
    expect(result.current.extraHeaders).toBeUndefined();

    await waitFor(() =>
      expect(result.current.extraHeaders).toEqual({ 'X-Nemo-Session-Id': 'uuid-1' })
    );
    expect(result.current.isPending).toBe(false);
    expect(requests.created).toEqual(['deployment-1']);
  });

  it('sends no header for a NAT deployment', async () => {
    vi.useFakeTimers();
    const requests = mockAgentSessions();
    const { result } = renderSession(deployment('deployment-1', 'nat-workflow-v1'));

    expect(result.current.isPending).toBe(false);
    expect(result.current.extraHeaders).toBeUndefined();
    await act(() => vi.advanceTimersByTimeAsync(1_000));
    expect(agentsCreateSession).not.toHaveBeenCalled();
    expect(requests.attempts).toEqual([]);
  });

  it("never pairs a new deployment with the previous deployment's session", async () => {
    const requests = mockAgentSessions();
    const { rerender, result } = renderSession();
    await waitFor(() => expect(result.current.extraHeaders).toBeDefined());

    rerender({ target: deployment('deployment-2') });

    expect(result.current.extraHeaders).toBeUndefined();
    expect(result.current.isPending).toBe(true);
    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
    await waitFor(() =>
      expect(result.current.extraHeaders).toEqual({ 'X-Nemo-Session-Id': 'uuid-2' })
    );
    expect(requests.created).toEqual(['deployment-1', 'deployment-2']);
  });

  it('closes the session and opens a new one on reset', async () => {
    const requests = mockAgentSessions();
    const { result } = renderSession();
    await waitFor(() => expect(result.current.extraHeaders).toBeDefined());

    act(() => {
      result.current.resetSession();
    });

    expect(result.current.extraHeaders).toBeUndefined();
    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
    await waitFor(() =>
      expect(result.current.extraHeaders).toEqual({ 'X-Nemo-Session-Id': 'uuid-2' })
    );
  });

  it('closes the session on unmount', async () => {
    const requests = mockAgentSessions();
    const { result, unmount } = renderSession();
    await waitFor(() => expect(result.current.extraHeaders).toBeDefined());

    unmount();

    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
  });

  it('closes a session that opens after the chat already left', async () => {
    let release = () => {};
    const requests = mockAgentSessions({
      createGate: new Promise<void>((resolve) => {
        release = resolve;
      }),
    });
    const { unmount } = renderSession();
    await waitFor(() => expect(requests.attempts).toHaveLength(1));

    unmount();
    release();

    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
  });

  it.each([
    ["Session ID 'agent-session-1' has expired and cannot be invoked.", 409],
    ["Session ID 'agent-session-1' has status 'closed' and cannot be invoked.", 409],
    ["Session ID 'agent-session-1' not found in workspace 'ws'.", 404],
    ["Session ID 'agent-session-1' was deleted before invocation.", 404],
    [
      "Session ID 'agent-session-1' is bound to deployment ID 'deployment-9'; it does not belong to requested deployment 'calc-deployment-1'.",
      409,
    ],
    [
      "Deployment ID 'deployment-9' for session ID 'agent-session-1' was not found in workspace 'ws'.",
      404,
    ],
  ])('opens a new session when the gateway says "%s"', async (detail, status) => {
    mockAgentSessions();
    const { result } = renderSession();
    await waitFor(() => expect(result.current.extraHeaders).toBeDefined());

    let recovered = false;
    act(() => {
      recovered = result.current.recoverFromError(gatewayError(status, detail));
    });

    expect(recovered).toBe(true);
    await waitFor(() =>
      expect(result.current.extraHeaders).toEqual({ 'X-Nemo-Session-Id': 'uuid-2' })
    );
  });

  it("ignores a late ended-session error from the previous deployment's session", async () => {
    const requests = mockAgentSessions();
    const { rerender, result } = renderSession();
    await waitFor(() => expect(result.current.extraHeaders).toBeDefined());
    const { recoverFromError: recoverFromPreviousSession } = result.current;

    rerender({ target: deployment('deployment-2') });
    await waitFor(() =>
      expect(result.current.extraHeaders).toEqual({ 'X-Nemo-Session-Id': 'uuid-2' })
    );

    let recovered = true;
    act(() => {
      recovered = recoverFromPreviousSession(
        gatewayError(404, "Session ID 'agent-session-1' not found in workspace 'ws'.")
      );
    });

    expect(recovered).toBe(false);
    expect(result.current.extraHeaders).toEqual({ 'X-Nemo-Session-Id': 'uuid-2' });
    expect(requests.attempts).toHaveLength(2);
  });

  it.each([
    gatewayError(409, "Session ID 'agent-session-1' is being modified concurrently."),
    gatewayError(503, "Could not persist activity for session ID 'agent-session-1'."),
    gatewayError(409, "Session ID 'agent-session-9' has expired and cannot be invoked."),
    Object.assign(new Error("Session ID 'agent-session-1' has expired and cannot be invoked."), {
      status: 502,
    }),
    new Error('502 Agent returned 500'),
  ])('keeps the session for "%s"', async (error) => {
    const requests = mockAgentSessions();
    const { result } = renderSession();
    await waitFor(() => expect(result.current.extraHeaders).toBeDefined());

    let recovered = true;
    act(() => {
      recovered = result.current.recoverFromError(error);
    });

    expect(recovered).toBe(false);
    expect(result.current.extraHeaders).toEqual({ 'X-Nemo-Session-Id': 'uuid-1' });
    expect(requests.attempts).toHaveLength(1);
  });

  it.each([503, 'network' as const])(
    'retries a transient create failure (%s) once',
    async (failure) => {
      const requests = mockAgentSessions({ failCreateWith: [failure] });
      const { result } = renderSession();

      await waitFor(
        () => expect(result.current.extraHeaders).toEqual({ 'X-Nemo-Session-Id': 'uuid-1' }),
        { timeout: 3000 }
      );
      expect(requests.attempts).toHaveLength(2);
      expect(handleGenericError).not.toHaveBeenCalled();
    }
  );

  it('keeps the chat usable unsessioned when the retry also fails', async () => {
    const requests = mockAgentSessions({ failCreateWith: [503, 503] });
    const { result } = renderSession();

    await waitFor(() => expect(result.current.isPending).toBe(false), { timeout: 3000 });
    expect(result.current.extraHeaders).toBeUndefined();
    expect(requests.attempts).toHaveLength(2);
    expect(handleGenericError).toHaveBeenCalledTimes(1);
  });

  it('does not retry or report a forbidden create', async () => {
    const requests = mockAgentSessions({ failCreateWith: [403] });
    const { result } = renderSession();

    await waitFor(() => expect(result.current.isPending).toBe(false));
    expect(result.current.extraHeaders).toBeUndefined();
    expect(requests.attempts).toHaveLength(1);
    expect(handleGenericError).not.toHaveBeenCalled();
    expect(logger.warn).toHaveBeenCalledTimes(1);
  });

  it('stops waiting for a create that never answers and keeps the chat usable', async () => {
    const requests = mockAgentSessions({ createGate: new Promise<void>(() => {}) });
    const { expire, timeout } = stallCreateUntilTimeout();
    const { result } = renderSession();
    await waitFor(() => expect(requests.attempts).toHaveLength(1));
    expect(result.current.isPending).toBe(true);

    act(() => {
      expire();
    });

    await waitFor(() => expect(result.current.isPending).toBe(false));
    expect(result.current.extraHeaders).toBeUndefined();
    expect(timeout).toHaveBeenCalledWith(10_000);
    expect(requests.attempts).toHaveLength(1);
    expect(handleGenericError).toHaveBeenCalledTimes(1);
  });

  it('gives a retry only what is left of the create deadline', async () => {
    const requests = mockAgentSessions({ failCreateWith: [503] });
    const { expire, timeout } = stallCreateUntilTimeout();
    const { result } = renderSession();
    await waitFor(() => expect(requests.attempts).toHaveLength(1));

    act(() => {
      expire();
    });

    await waitFor(() => expect(result.current.isPending).toBe(false), { timeout: 3000 });
    expect(result.current.extraHeaders).toBeUndefined();
    expect(timeout).toHaveBeenCalledTimes(1);
    expect(requests.attempts).toHaveLength(1);
  });

  it('tries again on reset after a create timed out', async () => {
    const requests = mockAgentSessions({ createGate: new Promise<void>(() => {}) });
    const { expire, timeout } = stallCreateUntilTimeout();
    const { result } = renderSession();
    await waitFor(() => expect(requests.attempts).toHaveLength(1));
    act(() => {
      expire();
    });
    await waitFor(() => expect(result.current.isPending).toBe(false));

    timeout.mockRestore();
    act(() => {
      result.current.resetSession();
    });

    expect(result.current.isPending).toBe(true);
    await waitFor(() => expect(requests.attempts).toHaveLength(2));
  });

  it('tries again on reset after a failed create', async () => {
    const requests = mockAgentSessions({ failCreateWith: [403] });
    const { result } = renderSession();
    await waitFor(() => expect(result.current.isPending).toBe(false));

    act(() => {
      result.current.resetSession();
    });

    await waitFor(() =>
      expect(result.current.extraHeaders).toEqual({ 'X-Nemo-Session-Id': 'uuid-1' })
    );
    expect(requests.attempts).toHaveLength(2);
  });
});
