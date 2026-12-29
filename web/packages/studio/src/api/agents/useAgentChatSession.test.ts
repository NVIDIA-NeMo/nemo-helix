// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { handleGenericError, logger } from '@nemo/common/src/utils/logger';
import { agentsCreateSession } from '@nemo/sdk/generated/agents/agent-sessions';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { useAgentChatSession } from '@studio/api/agents/useAgentChatSession';
import { mockAgentSessions } from '@studio/tests/util/mockAgentSessions';
import { renderHook, waitFor } from '@testing-library/react';
import { StrictMode } from 'react';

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
    wrapper: StrictMode,
  });

const header = (uuid: string) => ({ 'X-Nemo-Session-Id': uuid });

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
  it('opens no session until the first send, then reuses it', async () => {
    const requests = mockAgentSessions();
    const { result, unmount } = renderSession();
    expect(agentsCreateSession).not.toHaveBeenCalled();

    const sends = [result.current.getSessionHeaders(), result.current.getSessionHeaders()];
    expect(await Promise.all(sends)).toEqual([header('uuid-1'), header('uuid-1')]);
    expect(await result.current.getSessionHeaders()).toEqual(header('uuid-1'));
    expect(requests.created).toEqual(['deployment-1']);

    unmount();
    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
  });

  it('creates and closes nothing for a chat that is never used', () => {
    const requests = mockAgentSessions();
    const { result, unmount } = renderSession();

    result.current.resetSession();
    unmount();

    expect(agentsCreateSession).not.toHaveBeenCalled();
    expect(requests.closed).toEqual([]);
  });

  it('sends no header for a NAT deployment', async () => {
    mockAgentSessions();
    const { result } = renderSession(deployment('deployment-1', 'nat-workflow-v1'));

    expect(await result.current.getSessionHeaders()).toBeUndefined();
    expect(agentsCreateSession).not.toHaveBeenCalled();
  });

  it("never pairs a new deployment with the previous deployment's session", async () => {
    const requests = mockAgentSessions();
    const { rerender, result } = renderSession();
    await result.current.getSessionHeaders();

    rerender({ target: deployment('deployment-2') });

    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
    expect(requests.created).toEqual(['deployment-1']);
    expect(await result.current.getSessionHeaders()).toEqual(header('uuid-2'));
    expect(requests.created).toEqual(['deployment-1', 'deployment-2']);
  });

  it('stops a send whose deployment changes while its session is opening', async () => {
    let release = () => {};
    const requests = mockAgentSessions({
      createGate: new Promise<void>((resolve) => {
        release = resolve;
      }),
    });
    const { rerender, result } = renderSession();
    const headers = expect(result.current.getSessionHeaders()).rejects.toThrow(
      expect.objectContaining({ name: 'AbortError' })
    );
    await waitFor(() => expect(requests.attempts).toEqual(['deployment-1']));

    rerender({ target: deployment('deployment-2') });
    release();

    await headers;
    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
    expect(await result.current.getSessionHeaders()).toEqual(header('uuid-2'));
  });

  it('closes the session on reset and opens a new one on the next send', async () => {
    const requests = mockAgentSessions();
    const { result } = renderSession();
    await result.current.getSessionHeaders();

    result.current.resetSession();

    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
    expect(requests.created).toHaveLength(1);
    expect(await result.current.getSessionHeaders()).toEqual(header('uuid-2'));
  });

  it('closes a session that opens after the chat already left', async () => {
    let release = () => {};
    const requests = mockAgentSessions({
      createGate: new Promise<void>((resolve) => {
        release = resolve;
      }),
    });
    const { result, unmount } = renderSession();
    const headers = expect(result.current.getSessionHeaders()).rejects.toThrow(
      expect.objectContaining({ name: 'AbortError' })
    );
    await waitFor(() => expect(requests.attempts).toHaveLength(1));

    unmount();
    release();

    await headers;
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
  ])('replaces the session when the gateway says "%s"', async (detail, status) => {
    mockAgentSessions();
    const { result } = renderSession();
    await result.current.getSessionHeaders();

    expect(result.current.recoverFromError(gatewayError(status, detail))).toBe(true);
    expect(await result.current.getSessionHeaders()).toEqual(header('uuid-2'));
  });

  it("ignores a late ended-session error from the previous deployment's session", async () => {
    const requests = mockAgentSessions();
    const { rerender, result } = renderSession();
    await result.current.getSessionHeaders();
    const { recoverFromError: recoverFromPreviousSession } = result.current;

    rerender({ target: deployment('deployment-2') });
    await result.current.getSessionHeaders();

    expect(
      recoverFromPreviousSession(
        gatewayError(404, "Session ID 'agent-session-1' not found in workspace 'ws'.")
      )
    ).toBe(false);
    expect(await result.current.getSessionHeaders()).toEqual(header('uuid-2'));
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
    await result.current.getSessionHeaders();

    expect(result.current.recoverFromError(error)).toBe(false);
    expect(await result.current.getSessionHeaders()).toEqual(header('uuid-1'));
    expect(requests.attempts).toHaveLength(1);
  });

  it.each([503, 'network' as const])(
    'retries a transient create failure (%s) once',
    async (failure) => {
      const requests = mockAgentSessions({ failCreateWith: [failure] });
      const { result } = renderSession();

      expect(await result.current.getSessionHeaders()).toEqual(header('uuid-1'));
      expect(requests.attempts).toHaveLength(2);
      expect(handleGenericError).not.toHaveBeenCalled();
    }
  );

  it('keeps the chat usable unsessioned when the retry also fails', async () => {
    const requests = mockAgentSessions({ failCreateWith: [503, 503] });
    const { result } = renderSession();

    expect(await result.current.getSessionHeaders()).toBeUndefined();
    expect(await result.current.getSessionHeaders()).toBeUndefined();
    expect(requests.attempts).toHaveLength(2);
    expect(handleGenericError).toHaveBeenCalledTimes(1);
  });

  it('does not report a forbidden create, and tries again on reset', async () => {
    const requests = mockAgentSessions({ failCreateWith: [403] });
    const { result } = renderSession();

    expect(await result.current.getSessionHeaders()).toBeUndefined();
    expect(requests.attempts).toHaveLength(1);
    expect(handleGenericError).not.toHaveBeenCalled();
    expect(logger.warn).toHaveBeenCalledTimes(1);

    result.current.resetSession();
    expect(await result.current.getSessionHeaders()).toEqual(header('uuid-1'));
  });

  it('stops waiting for a create that never answers', async () => {
    const requests = mockAgentSessions({ createGate: new Promise<void>(() => {}) });
    const { expire, timeout } = stallCreateUntilTimeout();
    const { result } = renderSession();
    const headers = result.current.getSessionHeaders();
    await waitFor(() => expect(requests.attempts).toHaveLength(1));

    expire();

    expect(await headers).toBeUndefined();
    expect(timeout).toHaveBeenCalledWith(10_000);
    expect(handleGenericError).toHaveBeenCalledTimes(1);
  });

  it('gives a retry only what is left of the create deadline', async () => {
    const requests = mockAgentSessions({ failCreateWith: [503] });
    const { expire, timeout } = stallCreateUntilTimeout();
    const { result } = renderSession();
    const headers = result.current.getSessionHeaders();
    await waitFor(() => expect(requests.attempts).toHaveLength(1));

    expire();

    expect(await headers).toBeUndefined();
    expect(timeout).toHaveBeenCalledTimes(1);
    expect(requests.attempts).toHaveLength(1);
  });
});
