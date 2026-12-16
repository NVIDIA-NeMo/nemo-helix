// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Add, Close } from '@nemo/icons/icons';
import {
  Button,
  Flex,
  Popover,
  Spinner,
  Stack,
  Text,
  Tooltip,
} from '@nvidia/foundations-react-core';
import { ChatBubbleIcon } from '@studio/components/HelixAssistant/ChatBubbleIcon';
import { useBubbleTail } from '@studio/components/HelixAssistant/useBubbleTail';
import { useHelixPosition } from '@studio/components/HelixAssistant/useHelixPosition';
import { ROUTES } from '@studio/constants/routes';
import { ChatThreadErrorBoundary } from '@studio/routes/agents/AssistantChatRoute/ChatThreadErrorBoundary';
import { useAssistantChatContext } from '@studio/routes/agents/AssistantChatRoute/context/useAssistantChatContext';
import {
  lazy,
  Suspense,
  type FC,
  type MouseEvent,
  type PointerEvent,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
} from 'react';
import { matchPath, useLocation } from 'react-router';

// Static import would pull the whole chat surface into the entry chunk, since
// the launcher renders on every workspace page.
const importChatThread = () =>
  import('@studio/routes/agents/AssistantChatRoute/AssistantChatThread');

// lazy() caches a rejected import forever, so a retry needs a fresh component.
const createChatThread = () =>
  lazy(() => importChatThread().then((m) => ({ default: m.AssistantChatThread })));

const preloadChatThread = () => void importChatThread().catch(() => undefined);

const OPEN_LABEL = 'Open NeMo Assistant chat';
const CLOSE_LABEL = 'Close NeMo Assistant chat';
const HOVER_HINT = 'Ask NeMo Assistant (drag to move, double-click to reset)';

const chatThreadFallback = (
  <Flex align="center" justify="center" className="h-full">
    <Spinner size="medium" aria-label="Loading chat..." />
  </Flex>
);

/**
 * The NeMo Assistant launcher: a chat-bubble button that starts in the bottom-right of the screen
 * and opens the assistant chat in a panel anchored to it. The user can drag the button (or use the
 * arrow keys) to reposition it; the spot is remembered and the panel and its tail follow it.
 *
 * This is a thin view of the shared chat runtime (owned by AssistantChatProvider). Because the
 * runtime lives above the routes, opening the panel mid-run shows the live stream and
 * thinking/awaiting-input state. It must render inside that provider.
 */
export const HelixAssistant: FC = () => {
  const { pathname } = useLocation();
  // The full-page assistant shares this runtime; showing both would let them fight over one session.
  // The launcher is unmounted (not just hidden) there so it re-measures its button when it returns.
  const isOnAssistantRoute =
    matchPath({ path: ROUTES.workspace.assistantChat, end: true }, pathname) !== null;
  return isOnAssistantRoute ? null : <HelixLauncher />;
};

const HelixLauncher: FC = () => {
  const { chat, startNewChat } = useAssistantChatContext();
  const { decisionRequest, inputRequest, isRunning } = chat;
  const [isOpen, setIsOpen] = useState(false);
  const [hasUnreadResponse, setHasUnreadResponse] = useState(false);
  const [scrollToBottomSignal, setScrollToBottomSignal] = useState(0);
  const [hasOpened, setHasOpened] = useState(false);
  const [ChatThread, setChatThread] = useState(createChatThread);

  // Starting to drag the launcher closes the panel so it isn't left floating where it used to be.
  const closeChat = useCallback(() => setIsOpen(false), []);
  const {
    ref: triggerRef,
    position,
    placement,
    isDragging,
    consumeDragClick,
    handlers: dragHandlers,
  } = useHelixPosition({ onDragStart: closeChat });
  const contentRef = useRef<HTMLDivElement>(null);
  const tailLeft = useBubbleTail({ isOpen, anchorRef: triggerRef, contentRef });

  const retryChatThread = useCallback(() => setChatThread(() => createChatThread()), []);

  // While the agent is blocked on a permission/input request the stream stays
  // open (isRunning is still true), but it is waiting on the user rather than
  // thinking — surface the attention badge instead of the loading dots.
  const isAwaitingUserInput = !!decisionRequest || !!inputRequest;
  const statusId = useId();
  // Same precedence as the badge drawn on the launcher: thinking, then needs input, then unread.
  const statusText =
    isRunning && !isAwaitingUserInput
      ? 'NeMo Assistant is thinking'
      : isAwaitingUserInput
        ? 'NeMo Assistant needs your input'
        : hasUnreadResponse
          ? 'NeMo Assistant has a new response'
          : '';

  // Surface an unread badge when the agent finishes responding while the
  // panel is closed, and clear it the moment the user opens the chat.
  const wasRunningRef = useRef(false);
  useEffect(() => {
    if (isOpen) {
      setHasUnreadResponse(false);
    } else if (wasRunningRef.current && !isRunning) {
      setHasUnreadResponse(true);
    }
    wasRunningRef.current = isRunning;
  }, [isOpen, isRunning]);

  // The popover dismisses on Esc / outside click; just mirror that here.
  const handleOpenChange = useCallback((open: boolean) => {
    if (!open) {
      setIsOpen(false);
    }
  }, []);

  // The controlled popover treats this trigger as "outside" its content, so a
  // pointer-down would dismiss it right before the click re-opens it. Stop that
  // dismissal while open and let the click own the toggle.
  const handleTriggerPointerDown = useCallback(
    (event: PointerEvent<HTMLButtonElement>) => {
      if (isOpen) {
        event.stopPropagation();
      }
      dragHandlers.onPointerDown(event);
    },
    [dragHandlers, isOpen]
  );

  const handleTriggerClick = useCallback(
    (event: MouseEvent<HTMLButtonElement>) => {
      event.preventDefault();
      // The click that ends a drag is not a request to open or close the chat.
      if (consumeDragClick()) {
        return;
      }
      if (isOpen) {
        setIsOpen(false);
        return;
      }
      setIsOpen(true);
      setHasOpened(true);
      setScrollToBottomSignal((signal) => signal + 1);
    },
    [consumeDragClick, isOpen]
  );

  // Close the panel when the user follows an in-chat link to another route.
  // This runs on the bubble phase (not capture) so the link's own react-router
  // navigation happens first — closing the popover out from under the anchor
  // mid-click breaks client-side navigation and triggers a full reload.
  const handlePopoverLinkClick = useCallback((event: MouseEvent<HTMLElement>) => {
    if (event.target instanceof Element && event.target.closest('a[href]')) {
      setIsOpen(false);
    }
  }, []);

  return (
    <>
      <Popover
        ref={contentRef}
        align="end"
        open={isOpen}
        side={placement.side}
        className="relative z-[1001] data-[side=bottom]:mt-3.5 data-[side=top]:mb-3.5 !max-h-[calc(100vh-16px)] max-w-[calc(100vw-32px)] !overflow-visible !rounded-xl !bg-surface-sunken !p-0 dark:!bg-surface-raised"
        onOpenChange={handleOpenChange}
        slotContent={
          <>
            <Stack
              // eslint-disable-next-line no-restricted-syntax -- the panel's height fits the room left around the launcher, measured at runtime
              style={{ height: placement.maxHeight }}
              className="min-h-0 w-[min(420px,calc(100vw-32px))] overflow-hidden rounded-xl bg-surface-sunken p-density-md text-primary dark:bg-surface-raised"
              gap="density-md"
              onClick={handlePopoverLinkClick}
            >
              <Flex align="center" justify="between" gap="density-md">
                <Text kind="label/bold/md">NeMo Assistant</Text>
                <Flex align="center" gap="density-xs">
                  <Tooltip slotContent="New chat" side="bottom">
                    <Button
                      kind="tertiary"
                      size="small"
                      aria-label="New chat"
                      onClick={startNewChat}
                    >
                      <Add size="16" />
                    </Button>
                  </Tooltip>
                  <Button
                    kind="tertiary"
                    size="small"
                    aria-label="Close chat window"
                    onClick={() => setIsOpen(false)}
                  >
                    <Close size="16" />
                  </Button>
                </Flex>
              </Flex>
              <Stack className="min-h-0 flex-1 overflow-hidden">
                {hasOpened ? (
                  <ChatThreadErrorBoundary onRetry={retryChatThread}>
                    <Suspense fallback={chatThreadFallback}>
                      <ChatThread
                        chat={chat}
                        mode="compact"
                        scrollToBottomSignal={scrollToBottomSignal}
                      />
                    </Suspense>
                  </ChatThreadErrorBoundary>
                ) : null}
              </Stack>
            </Stack>
            {/* Speech-bubble tail pointing at the launcher, wherever the panel ended up relative to it. */}
            {tailLeft !== null ? (
              <span
                aria-hidden="true"
                data-testid="helix-bubble-tail"
                data-side={placement.side}
                // eslint-disable-next-line no-restricted-syntax -- the tail's offset is measured at runtime to point at the launcher
                style={{ left: tailLeft }}
                className={`pointer-events-none absolute size-4 rotate-45 border-base bg-surface-sunken dark:bg-surface-raised ${
                  placement.side === 'top'
                    ? '-bottom-2 border-b border-r'
                    : '-top-2 border-l border-t'
                }`}
              />
            ) : null}
          </>
        }
      >
        <button
          ref={triggerRef}
          type="button"
          aria-label={isOpen ? CLOSE_LABEL : OPEN_LABEL}
          title={isOpen ? CLOSE_LABEL : HOVER_HINT}
          aria-describedby={statusId}
          data-testid="helix-assistant-trigger"
          data-dragging={isDragging}
          // eslint-disable-next-line no-restricted-syntax -- the launcher's position is a user-dragged pixel value that cannot be a class
          style={{ right: position.right, bottom: position.bottom }}
          // touch-none: stop the browser scrolling the page instead of letting touch drag the launcher.
          className={`fixed z-[1000] flex size-14 touch-none items-center justify-center rounded-full bg-brand text-on-brand shadow-lg transition-transform focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand ${
            isDragging ? 'scale-110 cursor-grabbing' : 'cursor-grab hover:scale-105'
          }`}
          onMouseEnter={preloadChatThread}
          onPointerDown={handleTriggerPointerDown}
          onPointerMove={dragHandlers.onPointerMove}
          onPointerUp={dragHandlers.onPointerUp}
          onPointerCancel={dragHandlers.onPointerCancel}
          onKeyDown={dragHandlers.onKeyDown}
          onDoubleClick={dragHandlers.onDoubleClick}
          onClick={handleTriggerClick}
        >
          <ChatBubbleIcon className="size-8" data-testid="helix-chat-bubble-icon" />
          {isRunning && !isAwaitingUserInput ? (
            <span
              className="pointer-events-none absolute -right-1 -top-1 flex h-4 w-6 items-center justify-center gap-0.5 rounded-full border border-base bg-surface-sunken/90 dark:bg-surface-raised/90"
              data-testid="assistant-thinking-indicator"
            >
              <span
                className="size-1 rounded-full bg-brand motion-safe:animate-pulse"
                data-testid="assistant-thinking-dot"
              />
              <span
                className="size-1 rounded-full bg-brand motion-safe:animate-pulse [animation-delay:150ms]"
                data-testid="assistant-thinking-dot"
              />
              <span
                className="size-1 rounded-full bg-brand motion-safe:animate-pulse [animation-delay:300ms]"
                data-testid="assistant-thinking-dot"
              />
            </span>
          ) : isAwaitingUserInput || hasUnreadResponse ? (
            <span
              className="pointer-events-none absolute right-0 top-0 size-3 rounded-full bg-status-warning ring-2 ring-surface-sunken dark:ring-surface-raised"
              data-testid="assistant-unread-indicator"
            />
          ) : null}
        </button>
      </Popover>
      {/* The badges on the launcher are purely visual; this announces them and describes the button. */}
      <span id={statusId} role="status" className="sr-only">
        {statusText}
      </span>
    </>
  );
};
