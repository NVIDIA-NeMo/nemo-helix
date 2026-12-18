// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getAssistantActiveSessionStorageKey } from '@studio/routes/agents/AssistantChatRoute/activeSessionStorage';
import { AssistantSessionNotFoundError } from '@studio/routes/agents/AssistantChatRoute/api';
import { AssistantChatProvider } from '@studio/routes/agents/AssistantChatRoute/context/AssistantChatProvider';
import { useAssistantChatContext } from '@studio/routes/agents/AssistantChatRoute/context/useAssistantChatContext';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';

const mocks = vi.hoisted(() => ({
  applySession: vi.fn(),
  handleReset: vi.fn(),
  getAssistantSessionHistory: vi.fn(),
  hasActiveRun: false,
  isRunning: false,
  runtimeOptions: null as { studioPathname?: string } | null,
  studioNavigationRequest: null as object | null,
  sessionId: null as string | null,
  toastError: vi.fn(),
}));

vi.mock('@nemo/common/src/providers/toast/useToast', () => ({
  useToast: () => ({ error: mocks.toastError }),
}));

vi.mock('@studio/routes/agents/AssistantChatRoute/api', async (importOriginal) => ({
  ...(await importOriginal()),
  getAssistantSessionHistory: mocks.getAssistantSessionHistory,
}));

vi.mock('@studio/routes/agents/AssistantChatRoute/util', () => ({
  getAssistantHistoryMessages: () => [],
}));

vi.mock('@studio/routes/agents/AssistantChatRoute/useAssistantChatRuntime', () => ({
  useAssistantChatRuntime: (options: { studioPathname?: string }) => ({
    ...((mocks.runtimeOptions = options), {}),
    hasActiveRun: () => mocks.hasActiveRun,
    loadSession: mocks.applySession,
    handleReset: mocks.handleReset,
    isRunning: mocks.isRunning,
    sessionId: mocks.sessionId,
    studioNavigationRequest: mocks.studioNavigationRequest,
  }),
}));

const WORKSPACE = 'default';

const LoadButton = () => {
  const { loadSession, startNewChat } = useAssistantChatContext();
  return (
    <>
      <button type="button" onClick={() => loadSession('session-2')}>
        load
      </button>
      <button type="button" onClick={startNewChat}>
        new
      </button>
    </>
  );
};

const renderProvider = (children: ReactNode = <LoadButton />) =>
  render(
    <MemoryRouter initialEntries={[`/workspaces/${WORKSPACE}/jobs`]}>
      <AssistantChatProvider workspace={WORKSPACE}>{children}</AssistantChatProvider>
    </MemoryRouter>
  );

describe('AssistantChatProvider', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    mocks.sessionId = null;
    mocks.isRunning = false;
    mocks.hasActiveRun = false;
    mocks.runtimeOptions = null;
    mocks.studioNavigationRequest = null;
  });

  it('fetches history and loads it into the runtime on loadSession', async () => {
    mocks.getAssistantSessionHistory.mockResolvedValue({
      session_id: 'session-2',
      items: [],
      chat_artifacts: { selections: [], files: [], links: [], tools: [] },
    });

    renderProvider();
    await userEvent.click(screen.getByText('load'));

    await waitFor(() =>
      expect(mocks.applySession).toHaveBeenCalledWith(
        expect.objectContaining({ sessionId: 'session-2' })
      )
    );
  });

  it('cancels a pending session load when a new chat is started', async () => {
    let resolveHistory: ((value: unknown) => void) | undefined;
    mocks.getAssistantSessionHistory.mockReturnValue(
      new Promise((resolve) => {
        resolveHistory = resolve;
      })
    );

    renderProvider();
    const user = userEvent.setup();

    await user.click(screen.getByText('load'));
    await user.click(screen.getByText('new'));

    // The load resolves after the reset; it must not rehydrate the old session.
    resolveHistory?.({
      session_id: 'session-2',
      items: [],
      chat_artifacts: { selections: [], files: [], links: [], tools: [] },
    });

    await waitFor(() => expect(mocks.handleReset).toHaveBeenCalled());
    expect(mocks.applySession).not.toHaveBeenCalled();
  });

  it("drops a pending restore when the composer's Reset clears the thread", async () => {
    localStorage.setItem(getAssistantActiveSessionStorageKey(WORKSPACE), 'session-1');
    let resolveHistory: (value: unknown) => void = () => undefined;
    mocks.getAssistantSessionHistory.mockReturnValue(
      new Promise((resolve) => {
        resolveHistory = resolve;
      })
    );
    const ComposerReset = () => {
      const { chat } = useAssistantChatContext();
      return (
        <button type="button" onClick={chat.handleReset}>
          composer reset
        </button>
      );
    };

    renderProvider(<ComposerReset />);
    await waitFor(() => expect(mocks.getAssistantSessionHistory).toHaveBeenCalled());
    await userEvent.click(screen.getByText('composer reset'));
    await act(async () => {
      resolveHistory({
        session_id: 'session-1',
        items: [],
        chat_artifacts: { selections: [], files: [], links: [], tools: [] },
      });
      await Promise.resolve();
    });

    expect(mocks.handleReset).toHaveBeenCalled();
    expect(mocks.applySession).not.toHaveBeenCalled();
  });

  it('hydrates the stored active session on mount', async () => {
    localStorage.setItem(getAssistantActiveSessionStorageKey(WORKSPACE), 'session-1');
    mocks.getAssistantSessionHistory.mockResolvedValue({
      session_id: 'session-1',
      items: [],
      chat_artifacts: { selections: [], files: [], links: [], tools: [] },
    });

    renderProvider(<div />);

    await waitFor(() =>
      expect(mocks.applySession).toHaveBeenCalledWith(
        expect.objectContaining({ sessionId: 'session-1' })
      )
    );
  });

  it('forgets a stored active session when its history no longer exists', async () => {
    const storageKey = getAssistantActiveSessionStorageKey(WORKSPACE);
    localStorage.setItem(storageKey, 'missing-session');
    mocks.getAssistantSessionHistory.mockRejectedValue(
      new AssistantSessionNotFoundError('no such session history')
    );

    renderProvider(<div />);

    await waitFor(() => expect(localStorage.getItem(storageKey)).toBeNull());
    expect(mocks.applySession).not.toHaveBeenCalled();
    expect(mocks.toastError).not.toHaveBeenCalled();
  });

  it('does not forget a different active session when the stored one turns out to be missing', async () => {
    const storageKey = getAssistantActiveSessionStorageKey(WORKSPACE);
    localStorage.setItem(storageKey, 'missing-session');
    let rejectHistory: (error: Error) => void = () => undefined;
    mocks.getAssistantSessionHistory.mockReturnValue(
      new Promise((_resolve, reject) => {
        rejectHistory = reject;
      })
    );

    renderProvider(<div />);
    await waitFor(() => expect(mocks.getAssistantSessionHistory).toHaveBeenCalled());
    // A send starts a new session and stores it while the restore is still in flight.
    localStorage.setItem(storageKey, 'new-session');
    rejectHistory(new AssistantSessionNotFoundError('no such session history'));
    // Let the rejection settle, then check nothing wiped the newer pointer.
    await act(async () => {
      await Promise.resolve();
    });

    expect(localStorage.getItem(storageKey)).toBe('new-session');
  });

  it('drops a pending restore that finishes after the provider unmounts', async () => {
    localStorage.setItem(getAssistantActiveSessionStorageKey(WORKSPACE), 'session-1');
    let resolveHistory: (value: unknown) => void = () => undefined;
    mocks.getAssistantSessionHistory.mockReturnValue(
      new Promise((resolve) => {
        resolveHistory = resolve;
      })
    );

    const view = renderProvider(<div />);
    await waitFor(() => expect(mocks.getAssistantSessionHistory).toHaveBeenCalled());

    view.unmount();
    await act(async () => {
      resolveHistory({
        session_id: 'session-1',
        items: [],
        chat_artifacts: { selections: [], files: [], links: [], tools: [] },
      });
      await Promise.resolve();
    });

    expect(mocks.applySession).not.toHaveBeenCalled();
  });

  it('drops a pending restore while a submitted prompt awaits the navigation decision', async () => {
    localStorage.setItem(getAssistantActiveSessionStorageKey(WORKSPACE), 'session-1');
    let resolveHistory: (value: unknown) => void = () => undefined;
    mocks.getAssistantSessionHistory.mockReturnValue(
      new Promise((resolve) => {
        resolveHistory = resolve;
      })
    );

    const view = renderProvider(<div />);
    await waitFor(() => expect(mocks.getAssistantSessionHistory).toHaveBeenCalled());

    // The prompt is in the thread, but isRunning stays false until the user decides.
    mocks.studioNavigationRequest = { id: 'nav-1' };
    view.rerender(
      <MemoryRouter initialEntries={[`/workspaces/${WORKSPACE}/jobs`]}>
        <AssistantChatProvider workspace={WORKSPACE}>
          <div />
        </AssistantChatProvider>
      </MemoryRouter>
    );
    await act(async () => {
      resolveHistory({
        session_id: 'session-1',
        items: [],
        chat_artifacts: { selections: [], files: [], links: [], tools: [] },
      });
      await Promise.resolve();
    });

    expect(mocks.applySession).not.toHaveBeenCalled();
  });

  it('drops a restore that returns after a send claimed the run, before any render reflects it', async () => {
    localStorage.setItem(getAssistantActiveSessionStorageKey(WORKSPACE), 'session-1');
    let resolveHistory: (value: unknown) => void = () => undefined;
    mocks.getAssistantSessionHistory.mockReturnValue(
      new Promise((resolve) => {
        resolveHistory = resolve;
      })
    );

    renderProvider(<div />);
    await waitFor(() => expect(mocks.getAssistantSessionHistory).toHaveBeenCalled());

    // The runtime claimed the run synchronously; isRunning and the navigation request haven't
    // rendered yet, so only the synchronous check can see the send.
    mocks.hasActiveRun = true;
    await act(async () => {
      resolveHistory({
        session_id: 'session-1',
        items: [],
        chat_artifacts: { selections: [], files: [], links: [], tools: [] },
      });
      await Promise.resolve();
    });

    expect(mocks.applySession).not.toHaveBeenCalled();
  });

  it("reports idle once the composer's Reset cancels a pending restore", async () => {
    localStorage.setItem(getAssistantActiveSessionStorageKey(WORKSPACE), 'session-1');
    mocks.getAssistantSessionHistory.mockReturnValue(new Promise(() => undefined));
    const Probe = () => {
      const { chat, loadStatus } = useAssistantChatContext();
      return (
        <button type="button" onClick={chat.handleReset}>
          status:{loadStatus}
        </button>
      );
    };

    renderProvider(<Probe />);
    await screen.findByText('status:loading');
    await userEvent.click(screen.getByText('status:loading'));

    expect(await screen.findByText('status:idle')).toBeInTheDocument();
  });

  it('shares only the pathname, not the query string, with the assistant', () => {
    render(
      <MemoryRouter initialEntries={[`/workspaces/${WORKSPACE}/jobs?token=abc&tab=x`]}>
        <AssistantChatProvider workspace={WORKSPACE}>
          <div />
        </AssistantChatProvider>
      </MemoryRouter>
    );

    expect(mocks.runtimeOptions?.studioPathname).toBe(`/workspaces/${WORKSPACE}/jobs`);
  });

  it('drops a pending restore when a send starts so it cannot replace the new thread', async () => {
    localStorage.setItem(getAssistantActiveSessionStorageKey(WORKSPACE), 'session-1');
    let resolveHistory: (value: unknown) => void = () => undefined;
    mocks.getAssistantSessionHistory.mockReturnValue(
      new Promise((resolve) => {
        resolveHistory = resolve;
      })
    );

    const view = renderProvider(<div />);
    await waitFor(() => expect(mocks.getAssistantSessionHistory).toHaveBeenCalled());

    // The user sends from the launcher before the restore has come back.
    mocks.isRunning = true;
    view.rerender(
      <MemoryRouter initialEntries={[`/workspaces/${WORKSPACE}/jobs`]}>
        <AssistantChatProvider workspace={WORKSPACE}>
          <div />
        </AssistantChatProvider>
      </MemoryRouter>
    );
    await act(async () => {
      resolveHistory({
        session_id: 'session-1',
        items: [],
        chat_artifacts: { selections: [], files: [], links: [], tools: [] },
      });
      await Promise.resolve();
    });

    expect(mocks.applySession).not.toHaveBeenCalled();
  });
});
