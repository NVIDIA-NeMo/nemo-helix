// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { HelixAssistant } from '@studio/components/HelixAssistant';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { HELIX_ASSISTANT_POSITION_KEY } from '@studio/util/localStorage';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';

const mocks = vi.hoisted(() => ({
  chat: {
    decisionRequest: null,
    inputRequest: null,
    isRunning: false,
    messages: [],
  } as {
    decisionRequest: unknown;
    inputRequest: unknown;
    isRunning: boolean;
    messages: unknown[];
  },
  startNewChat: vi.fn(),
}));

vi.mock('@studio/routes/agents/AssistantChatRoute/context/useAssistantChatContext', () => ({
  useAssistantChatContext: () => ({
    chat: mocks.chat,
    loadStatus: 'idle',
    loadSession: vi.fn(),
    startNewChat: mocks.startNewChat,
  }),
}));

vi.mock('@studio/routes/agents/AssistantChatRoute/AssistantChatThread', () => ({
  AssistantChatThread: () => (
    <div data-testid="compact-chat-thread">
      <a href="/workspaces/default/jobs/job-1" onClick={(event) => event.preventDefault()}>
        Job details
      </a>
    </div>
  ),
}));

// A live tool call (no result yet) at the end of the latest assistant reply.
const runningTool = (toolName: string) => [
  {
    role: 'assistant',
    content: [{ type: 'tool-call', toolCallId: 'call-1', toolName, args: {}, argsText: '{}' }],
  },
];
const finishedReply = [
  { role: 'assistant', content: [{ type: 'text', text: 'Done.' }], status: { type: 'complete' } },
];

const getStateIcon = () => screen.getByTestId('helix-state-icon');

const getHelixElement = () => (
  <TestProviders>
    <MemoryRouter initialEntries={['/workspaces/default/jobs']}>
      <HelixAssistant />
    </MemoryRouter>
  </TestProviders>
);

const renderHelix = () => render(getHelixElement());

describe('HelixAssistant', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.chat.isRunning = false;
    mocks.chat.decisionRequest = null;
    mocks.chat.inputRequest = null;
    mocks.chat.messages = [];
  });

  it('renders a fixed bottom-right chat-bubble trigger with a hover hint', () => {
    renderHelix();

    const trigger = screen.getByRole('button', { name: 'Open NeMo Assistant chat' });
    expect(trigger).toHaveAttribute('title', expect.stringContaining('Ask NeMo Assistant'));
    expect(trigger).toHaveClass('fixed');
    expect(trigger).toHaveStyle({ right: '16px', bottom: '16px' });
    expect(screen.getByTestId('helix-chat-bubble-icon')).toBeInTheDocument();
  });

  it('opens and closes the compact chat from the trigger', async () => {
    renderHelix();
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Open NeMo Assistant chat' }));
    expect(await screen.findByTestId('compact-chat-thread')).toBeVisible();

    await user.click(screen.getByRole('button', { name: 'Close NeMo Assistant chat' }));
    await waitFor(() => expect(screen.getByTestId('compact-chat-thread')).not.toBeVisible());
  });

  it('anchors the chat to the trigger with a bubble tail and does not dim the page', async () => {
    renderHelix();
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Open NeMo Assistant chat' }));

    expect(await screen.findByTestId('helix-bubble-tail')).toBeInTheDocument();
    expect(screen.queryByTestId('assistant-chat-backdrop')).not.toBeInTheDocument();
  });

  it('does not offer a full-page chat from the panel header', async () => {
    renderHelix();
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Open NeMo Assistant chat' }));
    await screen.findByTestId('compact-chat-thread');

    expect(screen.queryByRole('button', { name: 'Open in main chat' })).not.toBeInTheDocument();
  });

  it('starts a new compact chat from the panel header', async () => {
    renderHelix();
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Open NeMo Assistant chat' }));
    // An icon-only button (named for assistive tech), not a labeled "+ New".
    const newChatButton = await screen.findByRole('button', { name: 'New chat' });
    expect(newChatButton).not.toHaveTextContent('New');
    await user.click(newChatButton);

    expect(mocks.startNewChat).toHaveBeenCalledOnce();
  });

  it('closes the compact chat when a chat link is clicked', async () => {
    renderHelix();
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Open NeMo Assistant chat' }));
    expect(await screen.findByTestId('compact-chat-thread')).toBeVisible();

    await user.click(screen.getByRole('link', { name: 'Job details' }));
    await waitFor(() => expect(screen.getByTestId('compact-chat-thread')).not.toBeVisible());
  });

  it('shows the chat bubble, still and with no state icon, when idle', () => {
    renderHelix();

    expect(getStateIcon()).toHaveAttribute('data-state', 'idle');
    expect(screen.getByTestId('helix-chat-bubble')).toHaveClass('opacity-100');
    expect(screen.getByTestId('helix-chat-bubble').className).not.toMatch(/animate-/);
    expect(screen.queryByTestId(/^helix-state-icon-/)).not.toBeInTheDocument();
  });

  it('shows the thinking icon in place of the bubble while the agent is running', () => {
    mocks.chat.isRunning = true;

    renderHelix();

    expect(getStateIcon()).toHaveAttribute('data-state', 'thinking');
    expect(screen.getByTestId('helix-state-icon-thinking')).toBeInTheDocument();
    expect(screen.getByTestId('helix-chat-bubble')).toHaveClass('opacity-0');
    expect(screen.queryByTestId('assistant-unread-indicator')).not.toBeInTheDocument();
  });

  it.each([
    ['building', 'write_file'],
    ['docs', 'search_docs'],
  ])('shows the %s icon while a %s tool call is in flight', (state, toolName) => {
    mocks.chat.isRunning = true;
    mocks.chat.messages = runningTool(toolName);

    renderHelix();

    expect(getStateIcon()).toHaveAttribute('data-state', state);
    expect(screen.getByTestId(`helix-state-icon-${state}`)).toBeInTheDocument();
  });

  it('shows the done icon after a run finishes successfully', () => {
    const view = renderHelix();
    mocks.chat.isRunning = true;
    view.rerender(getHelixElement());
    mocks.chat.isRunning = false;
    mocks.chat.messages = finishedReply;
    view.rerender(getHelixElement());

    expect(getStateIcon()).toHaveAttribute('data-state', 'done');
    expect(screen.getByTestId('helix-state-icon-done')).toBeInTheDocument();
  });

  it('goes back to idle, not done, after a run that did not complete', () => {
    const view = renderHelix();
    mocks.chat.isRunning = true;
    view.rerender(getHelixElement());
    mocks.chat.isRunning = false;
    mocks.chat.messages = [
      {
        role: 'assistant',
        content: [{ type: 'text', text: 'Oops' }],
        status: { type: 'incomplete', reason: 'error' },
      },
    ];
    view.rerender(getHelixElement());

    expect(getStateIcon()).toHaveAttribute('data-state', 'idle');
  });

  it('surfaces an unread badge after a response finishes while closed', () => {
    const view = renderHelix();

    expect(screen.queryByTestId('assistant-unread-indicator')).not.toBeInTheDocument();

    mocks.chat.isRunning = true;
    view.rerender(getHelixElement());
    mocks.chat.isRunning = false;
    view.rerender(getHelixElement());

    expect(screen.getByTestId('assistant-unread-indicator')).toBeInTheDocument();
  });

  it('shows the input icon and the attention badge while awaiting user input', () => {
    mocks.chat.isRunning = true;
    mocks.chat.messages = runningTool('write_file');
    mocks.chat.inputRequest = { requestId: 'request-1', kind: 'dataset_file', input: {} };

    renderHelix();

    expect(getStateIcon()).toHaveAttribute('data-state', 'input');
    expect(screen.getByTestId('helix-state-icon-input')).toBeInTheDocument();
    expect(screen.getByTestId('assistant-unread-indicator')).toBeInTheDocument();
  });

  describe('status for assistive technology', () => {
    const getStatus = () => screen.getByRole('status');

    it('announces nothing when idle', () => {
      renderHelix();

      expect(getStatus()).toHaveTextContent('');
    });

    it('announces that the assistant is thinking', () => {
      mocks.chat.isRunning = true;

      renderHelix();

      expect(getStatus()).toHaveTextContent('NeMo Assistant is thinking');
      expect(screen.getByTestId('helix-assistant-trigger')).toHaveAccessibleDescription(
        'NeMo Assistant is thinking'
      );
    });

    it('announces that it needs input, instead of thinking, while awaiting user input', () => {
      mocks.chat.isRunning = true;
      mocks.chat.inputRequest = { requestId: 'request-1', kind: 'dataset_file', input: {} };

      renderHelix();

      expect(getStatus()).toHaveTextContent('NeMo Assistant needs your input');
    });

    it.each([
      ['write_file', 'NeMo Assistant is working'],
      ['search_docs', 'NeMo Assistant is reading'],
    ])('announces what a %s tool call is doing', (toolName, status) => {
      mocks.chat.isRunning = true;
      mocks.chat.messages = runningTool(toolName);

      renderHelix();

      expect(getStatus()).toHaveTextContent(status);
    });

    it('announces that it finished after a successful run', () => {
      const view = renderHelix();
      mocks.chat.isRunning = true;
      view.rerender(getHelixElement());
      mocks.chat.isRunning = false;
      mocks.chat.messages = finishedReply;
      view.rerender(getHelixElement());

      expect(getStatus()).toHaveTextContent('NeMo Assistant finished responding');
    });

    it('announces a new response after one finishes while closed, and clears it on open', async () => {
      const user = userEvent.setup();
      const view = renderHelix();
      mocks.chat.isRunning = true;
      view.rerender(getHelixElement());
      mocks.chat.isRunning = false;
      view.rerender(getHelixElement());

      expect(getStatus()).toHaveTextContent('NeMo Assistant has a new response');

      await user.click(screen.getByRole('button', { name: 'Open NeMo Assistant chat' }));
      await waitFor(() => expect(getStatus()).toHaveTextContent(''));
    });

    it('keeps the trigger name unchanged by the status', () => {
      mocks.chat.isRunning = true;

      renderHelix();

      expect(screen.getByRole('button', { name: 'Open NeMo Assistant chat' })).toBeInTheDocument();
    });
  });

  describe('moving the trigger', () => {
    // jsdom has no layout: the trigger measures 0x0 and the viewport falls back to 1024x768.
    const START = { clientX: 500, clientY: 400 };

    const getTrigger = () => screen.getByTestId('helix-assistant-trigger');
    const getSavedPosition = () =>
      JSON.parse(localStorage.getItem(HELIX_ASSISTANT_POSITION_KEY) ?? 'null');

    const dragBy = async (
      user: ReturnType<typeof userEvent.setup>,
      deltaX: number,
      deltaY: number
    ) =>
      user.pointer([
        { keys: '[MouseLeft>]', target: getTrigger(), coords: START },
        { coords: { clientX: START.clientX + deltaX, clientY: START.clientY + deltaY } },
        { keys: '[/MouseLeft]' },
      ]);

    beforeEach(() => {
      localStorage.clear();
    });

    it('moves when dragged, remembers the spot, and does not open the chat', async () => {
      renderHelix();
      const user = userEvent.setup();

      // Dragging left/up moves it away from the bottom-right corner.
      await dragBy(user, -100, -50);

      expect(getTrigger()).toHaveStyle({ right: '116px', bottom: '66px' });
      expect(getSavedPosition()).toEqual({ right: 116, bottom: 66 });
      expect(screen.queryByTestId('compact-chat-thread')).not.toBeInTheDocument();
      expect(getTrigger()).toHaveAttribute('aria-label', 'Open NeMo Assistant chat');
    });

    it('keeps following the first finger when a second finger touches down mid-drag', () => {
      renderHelix();
      const trigger = getTrigger();
      const touch = (pointerId: number, x: number, y: number) => ({
        pointerId,
        pointerType: 'touch',
        button: 0,
        clientX: x,
        clientY: y,
      });

      fireEvent.pointerDown(trigger, touch(1, START.clientX, START.clientY));
      fireEvent.pointerMove(trigger, touch(1, START.clientX - 60, START.clientY - 30));
      // A second finger lands on the launcher and lifts without moving.
      fireEvent.pointerDown(trigger, touch(2, START.clientX, START.clientY));
      fireEvent.pointerUp(trigger, touch(2, START.clientX, START.clientY));
      // The first finger carries on, then lifts.
      fireEvent.pointerMove(trigger, touch(1, START.clientX - 100, START.clientY - 50));
      fireEvent.pointerUp(trigger, touch(1, START.clientX - 100, START.clientY - 50));

      expect(trigger).toHaveStyle({ right: '116px', bottom: '66px' });
      expect(getSavedPosition()).toEqual({ right: 116, bottom: 66 });
      expect(trigger).toHaveAttribute('data-dragging', 'false');
    });

    it('treats a tiny movement as a click, not a drag', async () => {
      renderHelix();
      const user = userEvent.setup();

      await dragBy(user, 2, -2);

      expect(await screen.findByTestId('compact-chat-thread')).toBeVisible();
      expect(getSavedPosition()).toBeNull();
      expect(getTrigger()).toHaveStyle({ right: '16px', bottom: '16px' });
    });

    it('can still be clicked open after having been dragged', async () => {
      renderHelix();
      const user = userEvent.setup();

      await dragBy(user, -100, -50);
      await user.click(getTrigger());

      expect(await screen.findByTestId('compact-chat-thread')).toBeVisible();
    });

    it('starts where the user last left it', () => {
      localStorage.setItem(
        HELIX_ASSISTANT_POSITION_KEY,
        JSON.stringify({ right: 300, bottom: 200 })
      );

      renderHelix();

      expect(getTrigger()).toHaveStyle({ right: '300px', bottom: '200px' });
    });

    it.each([
      ['not an object', '"nope"'],
      ['missing a field', JSON.stringify({ right: 300 })],
      ['non-numeric', JSON.stringify({ right: 'a', bottom: 'b' })],
      ['not valid JSON', '{oops'],
    ])('falls back to the default corner when the saved position is %s', (_label, raw) => {
      localStorage.setItem(HELIX_ASSISTANT_POSITION_KEY, raw);

      renderHelix();

      expect(getTrigger()).toHaveStyle({ right: '16px', bottom: '16px' });
    });

    it('keeps it fully on-screen when dragged past an edge', async () => {
      renderHelix();
      const user = userEvent.setup();

      // Far down and to the right: pinned to the bottom-right with the edge margin.
      await dragBy(user, 5000, 5000);
      expect(getTrigger()).toHaveStyle({ right: '8px', bottom: '8px' });

      // Far up and to the left: pinned to the top-left, one edge margin in from the viewport.
      await dragBy(user, -5000, -5000);
      expect(getTrigger()).toHaveStyle({ right: '1016px', bottom: '760px' });
    });

    it('returns to the default corner on double-click and forgets the saved spot', async () => {
      localStorage.setItem(
        HELIX_ASSISTANT_POSITION_KEY,
        JSON.stringify({ right: 300, bottom: 200 })
      );
      renderHelix();
      const user = userEvent.setup();

      await user.dblClick(getTrigger());

      expect(getTrigger()).toHaveStyle({ right: '16px', bottom: '16px' });
      expect(getSavedPosition()).toBeNull();
    });

    it('moves with the arrow keys, and further with Shift', async () => {
      renderHelix();
      const user = userEvent.setup();

      await user.tab();
      expect(getTrigger()).toHaveFocus();

      await user.keyboard('{ArrowLeft}');
      expect(getTrigger()).toHaveStyle({ right: '32px', bottom: '16px' });

      await user.keyboard('{ArrowUp}');
      expect(getTrigger()).toHaveStyle({ right: '32px', bottom: '32px' });

      await user.keyboard('{Shift>}{ArrowUp}{/Shift}');
      expect(getTrigger()).toHaveStyle({ right: '32px', bottom: '96px' });

      // Right/down head back towards the corner, and stop at the edge margin.
      await user.keyboard('{ArrowRight}{ArrowRight}{ArrowRight}');
      expect(getTrigger()).toHaveStyle({ right: '8px' });
      expect(getSavedPosition()).toEqual({ right: 8, bottom: 96 });
    });

    it('opens the panel above it by default, with the tail pointing down at it', async () => {
      renderHelix();
      const user = userEvent.setup();

      await user.click(getTrigger());

      expect(await screen.findByTestId('helix-bubble-tail')).toHaveAttribute('data-side', 'top');
    });

    it('opens the panel below it when it has been moved near the top', async () => {
      localStorage.setItem(
        HELIX_ASSISTANT_POSITION_KEY,
        JSON.stringify({ right: 16, bottom: 700 })
      );
      renderHelix();
      const user = userEvent.setup();

      await user.click(getTrigger());

      expect(await screen.findByTestId('helix-bubble-tail')).toHaveAttribute('data-side', 'bottom');
    });

    it('closes an open chat when the trigger starts being dragged', async () => {
      renderHelix();
      const user = userEvent.setup();

      await user.click(getTrigger());
      expect(await screen.findByTestId('compact-chat-thread')).toBeVisible();
      expect(getTrigger()).toHaveAttribute('aria-label', 'Close NeMo Assistant chat');

      await dragBy(user, -100, -50);

      expect(getTrigger()).toHaveAttribute('aria-label', 'Open NeMo Assistant chat');
      expect(getTrigger()).toHaveStyle({ right: '116px', bottom: '66px' });
    });
  });
});
