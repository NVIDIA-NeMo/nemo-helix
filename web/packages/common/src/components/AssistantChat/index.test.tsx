// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  AssistantRuntimeProvider,
  type ThreadMessageLike,
  type ToolCallMessagePartComponent,
  useExternalStoreRuntime,
} from '@assistant-ui/react';
import { AssistantChatThread } from '@nemo/common/src/components/AssistantChat/AssistantChatThread';
import {
  describeChatError,
  GENERIC_CHAT_ERROR,
} from '@nemo/common/src/components/AssistantChat/describeChatError';
import { AssistantChat } from '@nemo/common/src/components/AssistantChat/index';
import { ASSISTANT_COLLAPSED_STUDIO_DETAILS_TOOL_NAME } from '@nemo/common/src/components/AssistantChat/toolParts';
import { MockToastProvider } from '@nemo/common/src/tests/MockToastProvider';
import {
  ThemeProvider as KaizenThemeProvider,
  TooltipProvider,
} from '@nvidia/foundations-react-core';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ChatCompletion, ChatCompletionChunk } from 'openai/resources/index.mjs';
import type { Stream } from 'openai/streaming.mjs';
import { type ReactElement, useState } from 'react';

const mocks = vi.hoisted(() => ({
  createChatCompletion: vi.fn(),
  createEmbedding: vi.fn(),
}));

vi.mock('@nemo/common/src/hooks/useChatCompletion', () => ({
  useChatCompletion: () => ({
    mutateAsync: mocks.createChatCompletion,
  }),
}));

vi.mock('@nemo/common/src/hooks/useEmbedding', () => ({
  useEmbedding: () => ({ mutateAsync: mocks.createEmbedding }),
}));

const createCompletion = (content: string): ChatCompletion => ({
  id: 'completion-id',
  object: 'chat.completion',
  created: 1740419165,
  model: 'test-model',
  choices: [
    {
      index: 0,
      message: {
        role: 'assistant',
        content,
        refusal: null,
      },
      finish_reason: 'stop',
      logprobs: null,
    },
  ],
});

const createCompletionChunk = (content: string): ChatCompletionChunk => ({
  id: 'completion-id',
  object: 'chat.completion.chunk',
  created: 1740419165,
  model: 'test-model',
  choices: [
    {
      index: 0,
      delta: content ? { content } : {},
      finish_reason: null,
      logprobs: null,
    },
  ],
});

const createImageCompletionChunk = (imageUrl: string): ChatCompletionChunk =>
  ({
    id: 'completion-id',
    object: 'chat.completion.chunk',
    created: 1740419165,
    model: 'test-image-model',
    choices: [
      {
        index: 0,
        delta: { images: [{ image_url: { url: imageUrl } }] },
        finish_reason: null,
        logprobs: null,
      },
    ],
  }) as unknown as ChatCompletionChunk;

const createReasoningCompletionChunk = (reasoning: string): ChatCompletionChunk =>
  ({
    id: 'completion-id',
    object: 'chat.completion.chunk',
    created: 1740419165,
    model: 'test-model',
    choices: [
      {
        index: 0,
        delta: { reasoning_content: reasoning },
        finish_reason: null,
        logprobs: null,
      },
    ],
  }) as unknown as ChatCompletionChunk;

const createFinishChunk = (
  finishReason: ChatCompletionChunk.Choice['finish_reason']
): ChatCompletionChunk => ({
  ...createCompletionChunk(''),
  choices: [{ index: 0, delta: {}, finish_reason: finishReason, logprobs: null }],
});

const createStream = (...chunks: ChatCompletionChunk[]): Stream<ChatCompletionChunk> =>
  ({
    controller: new AbortController(),
    async *[Symbol.asyncIterator]() {
      yield* chunks;
    },
  }) as unknown as Stream<ChatCompletionChunk>;

const createHangingStream = (content: string): Stream<ChatCompletionChunk> => {
  const controller = new AbortController();
  const waitForAbort = () =>
    new Promise<void>((resolve) => {
      if (controller.signal.aborted) {
        resolve();
        return;
      }

      controller.signal.addEventListener('abort', () => resolve(), { once: true });
    });

  return {
    controller,
    async *[Symbol.asyncIterator]() {
      yield createCompletionChunk(content);
      await waitForAbort();
    },
  } as unknown as Stream<ChatCompletionChunk>;
};

const completion = createCompletion('Hello from inference gateway.');
const interactionTimeoutMs = 10_000;
const defaultStaticMessages: readonly ThreadMessageLike[] = [
  {
    role: 'user',
    content: [{ type: 'text', text: 'Existing prompt' }],
  },
  {
    role: 'assistant',
    content: [{ type: 'text', text: 'Existing response' }],
    status: { type: 'complete', reason: 'stop' },
  },
];

interface CompletionRequestWithSignal {
  signal?: AbortSignal;
}

const withProviders = (element: ReactElement) => (
  <KaizenThemeProvider className="h-full" density="standard" theme="light">
    <MockToastProvider>
      <TooltipProvider>{element}</TooltipProvider>
    </MockToastProvider>
  </KaizenThemeProvider>
);

const renderAssistantChat = (element: ReactElement) => render(withProviders(element));

const StaticAssistantChatThread = ({
  hideAssistantMessageActions,
  isRunning = false,
  messages: initialMessages = defaultStaticMessages,
  toolCallPartComponent,
}: {
  hideAssistantMessageActions?: boolean;
  isRunning?: boolean;
  messages?: readonly ThreadMessageLike[];
  toolCallPartComponent?: ToolCallMessagePartComponent;
}) => {
  const [messages, setMessages] = useState<readonly ThreadMessageLike[]>(initialMessages);
  const runtime = useExternalStoreRuntime<ThreadMessageLike>({
    messages,
    setMessages,
    isRunning,
    onNew: async () => undefined,
    onEdit: async () => undefined,
    onReload: async () => undefined,
    onCancel: async () => undefined,
    convertMessage: (message) => message,
    unstable_capabilities: {
      copy: true,
    },
  });

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <AssistantChatThread
        hideAssistantMessageActions={hideAssistantMessageActions}
        placeholder="Task prompt"
        onReset={() => undefined}
        toolCallPartComponent={toolCallPartComponent}
      />
    </AssistantRuntimeProvider>
  );
};

const ToolCallIdPart: ToolCallMessagePartComponent = ({ toolName, toolCallId }) => (
  <div data-testid="tool-part">{`${toolName}:${toolCallId}`}</div>
);

const ControlledAssistantChatThread = ({
  isRunning = false,
  messages,
}: {
  isRunning?: boolean;
  messages: readonly ThreadMessageLike[];
}) => {
  const runtime = useExternalStoreRuntime<ThreadMessageLike>({
    messages,
    isRunning,
    onNew: async () => undefined,
    convertMessage: (message) => message,
  });

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <AssistantChatThread
        hideAssistantMessageActions
        placeholder="Task prompt"
        onReset={() => undefined}
        toolCallPartComponent={ToolCallIdPart}
      />
    </AssistantRuntimeProvider>
  );
};

const createDeferred = () => {
  let resolve: () => void = () => undefined;
  const promise = new Promise<void>((resolvePromise) => {
    resolve = resolvePromise;
  });
  return { promise, resolve };
};

const searchToolCallChunk = {
  ...createCompletionChunk(''),
  choices: [
    {
      index: 0,
      delta: {
        tool_calls: [{ index: 0, id: 'call_a', function: { name: 'search', arguments: '{}' } }],
      },
      finish_reason: null,
      logprobs: null,
    },
  ],
} as ChatCompletionChunk;

const createWorkStream = (beforeAnswer?: Promise<void>): Stream<ChatCompletionChunk> =>
  ({
    controller: new AbortController(),
    async *[Symbol.asyncIterator]() {
      yield createReasoningCompletionChunk('Plan.');
      yield searchToolCallChunk;
      await beforeAnswer;
      yield createCompletionChunk('It is sunny.');
    },
  }) as unknown as Stream<ChatCompletionChunk>;

const createCollapsedDetailsPart = (label: string) =>
  ({
    type: 'tool-call',
    toolCallId: 'assistant-collapsed-studio-details',
    toolName: ASSISTANT_COLLAPSED_STUDIO_DETAILS_TOOL_NAME,
    args: {
      label,
      parts: [{ type: 'tool-call', toolCallId: 'call_a', toolName: 'search', args: {} }],
    },
  }) as const;

const stepChunk = (step: Record<string, unknown>) =>
  ({
    ...createCompletionChunk(''),
    choices: [{ index: 0, delta: { nemo_step: step }, finish_reason: null }],
  }) as unknown as ChatCompletionChunk;

describe('AssistantChat', { timeout: interactionTimeoutMs }, () => {
  beforeEach(() => {
    mocks.createChatCompletion.mockReset();
    mocks.createChatCompletion.mockResolvedValue(completion);
  });

  it(
    'sends the reasoning setting with the request',
    async () => {
      renderAssistantChat(
        <AssistantChat model="test-model" workspace="default" reasoning={{ effort: 'low' }} />
      );

      await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Hello model');
      await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

      await waitFor(() =>
        expect(mocks.createChatCompletion).toHaveBeenCalledWith(
          expect.objectContaining({ reasoning: { effort: 'low' } })
        )
      );
    },
    interactionTimeoutMs
  );

  it(
    'sends text prompts through useChatCompletion',
    async () => {
      renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);

      await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Hello model');
      await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

      expect(await screen.findByText('Hello from inference gateway.')).toBeInTheDocument();
      expect(screen.getByText('Hello model')).toBeInTheDocument();

      await waitFor(() =>
        expect(mocks.createChatCompletion).toHaveBeenCalledWith(
          expect.objectContaining({
            model: 'test-model',
            workspace: 'default',
            stream: true,
            messages: [{ role: 'user', content: 'Hello model' }],
          })
        )
      );
    },
    interactionTimeoutMs
  );

  it('resends a prompt after a failed reply without the failed turn in its history', async () => {
    mocks.createChatCompletion.mockRejectedValueOnce(new Error('503 Service Unavailable'));
    renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);
    const prompt = screen.getByRole('textbox', { name: /Task prompt/i });

    await userEvent.type(prompt, 'Hello model');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));
    expect(await screen.findAllByText(GENERIC_CHAT_ERROR)).not.toHaveLength(0);

    await userEvent.type(prompt, 'Hello model');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    expect(await screen.findByText('Hello from inference gateway.')).toBeInTheDocument();
    expect(mocks.createChatCompletion).toHaveBeenLastCalledWith(
      expect.objectContaining({ messages: [{ role: 'user', content: 'Hello model' }] })
    );
  });

  it('allows a caller to render trusted Markdown links in messages', async () => {
    mocks.createChatCompletion.mockResolvedValueOnce(
      createCompletion('[Trace source](#zoomer-node=summary-1)')
    );
    renderAssistantChat(
      <AssistantChat
        model="test-model"
        workspace="default"
        messageContentProps={{
          markdownLinkComponent: ({ href, children }) => <a href={href}>{children}</a>,
        }}
      />
    );

    await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Show evidence');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    expect(await screen.findByRole('link', { name: 'Trace source' })).toHaveAttribute(
      'href',
      '#zoomer-node=summary-1'
    );
  });

  it('renders base64 images returned by an image model stream', async () => {
    const imageUrl = 'data:image/png;base64,iVBORw0KGgo=';
    const stream = {
      controller: new AbortController(),
      async *[Symbol.asyncIterator]() {
        yield createImageCompletionChunk(imageUrl);
        yield createFinishChunk('stop');
      },
    } as unknown as Stream<ChatCompletionChunk>;
    mocks.createChatCompletion.mockResolvedValueOnce(stream);

    renderAssistantChat(<AssistantChat model="test-image-model" workspace="default" />);

    await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Make an image');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    expect(await screen.findByRole('img', { name: /Attached image/i })).toHaveAttribute(
      'src',
      imageUrl
    );
  });

  it('renders streamed reasoning as a collapsible thinking block', async () => {
    const stream = {
      controller: new AbortController(),
      async *[Symbol.asyncIterator]() {
        yield createReasoningCompletionChunk('Weighing ');
        yield createReasoningCompletionChunk('options.');
        yield createCompletionChunk('Done.');
        yield createFinishChunk('stop');
      },
    } as unknown as Stream<ChatCompletionChunk>;
    mocks.createChatCompletion.mockResolvedValueOnce(stream);

    renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);

    await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Think');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    expect(await screen.findByText('Done.')).toBeInTheDocument();
    expect(screen.getByTestId('assistant-work-group-label')).toHaveTextContent(/^Thought/);
    expect(screen.getByTestId('assistant-work-thought')).toHaveTextContent(
      'ThoughtWeighing options.'
    );
  });

  it.each([
    {
      name: 'hits the token limit while reasoning',
      chunks: [createReasoningCompletionChunk('Still thinking'), createFinishChunk('length')],
      notice: /truncated by max tokens/i,
    },
    {
      name: 'is stopped by the content filter',
      chunks: [createCompletionChunk('Partial answer'), createFinishChunk('content_filter')],
      notice: /content filter/i,
    },
    {
      name: 'ends without a finish reason',
      chunks: [createCompletionChunk('Partial answer')],
      notice: /ended unexpectedly/i,
    },
    {
      name: 'finishes with reasoning but no answer',
      chunks: [createReasoningCompletionChunk('Still thinking'), createFinishChunk('stop')],
      notice: /without returning a response/i,
    },
  ])('warns when the reply $name', async ({ chunks, notice }) => {
    mocks.createChatCompletion.mockResolvedValueOnce(createStream(...chunks));

    renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);

    await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Think');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    expect(await screen.findByTestId('assistant-chat-stopped-early-banner')).toHaveTextContent(
      notice
    );
    expect(screen.queryByTestId('assistant-chat-error-banner')).not.toBeInTheDocument();
  });

  it('does not warn when a streamed reply finishes with an answer', async () => {
    mocks.createChatCompletion.mockResolvedValueOnce(
      createStream(createCompletionChunk('All done.'), createFinishChunk('stop'))
    );

    renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);

    await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Hello');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    expect(await screen.findByText('All done.')).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: /Regenerate response/i })).toBeInTheDocument();
    expect(screen.queryByTestId('assistant-chat-stopped-early-banner')).not.toBeInTheDocument();
  });

  it('does not warn when a non-streamed reply finishes with an answer', async () => {
    renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);

    await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Hello');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    expect(await screen.findByText('Hello from inference gateway.')).toBeInTheDocument();
    expect(screen.queryByTestId('assistant-chat-stopped-early-banner')).not.toBeInTheDocument();
  });

  it('leaves the wait for extra headers out of the reported timing', async () => {
    const headerWaitMs = 60_000;
    const realNow = performance.now.bind(performance);
    let waitedMs = 0;
    const now = vi.spyOn(performance, 'now').mockImplementation(() => realNow() + waitedMs);
    const extraHeaders = async () => {
      waitedMs = headerWaitMs;
      return { 'X-Nemo-Session-Id': 'session-1' };
    };
    mocks.createChatCompletion.mockResolvedValueOnce(createStream(createCompletionChunk('Hi.')));
    const onMessageComplete = vi.fn();

    try {
      renderAssistantChat(
        <AssistantChat
          model="test-model"
          workspace="default"
          extraHeaders={extraHeaders}
          onMessageComplete={onMessageComplete}
        />
      );
      await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Hello');
      await userEvent.click(screen.getByRole('button', { name: /Submit/i }));
      await waitFor(() => expect(onMessageComplete).toHaveBeenCalled());
    } finally {
      now.mockRestore();
    }

    const { ttftMs, totalMs } = onMessageComplete.mock.calls[0][0];
    expect(ttftMs).toBeLessThan(headerWaitMs);
    expect(totalMs).toBeLessThan(headerWaitMs);
  });

  it('counts reasoning-only chunks when the server reports no usage', async () => {
    const stream = {
      controller: new AbortController(),
      async *[Symbol.asyncIterator]() {
        yield createReasoningCompletionChunk('a');
      },
    } as unknown as Stream<ChatCompletionChunk>;
    mocks.createChatCompletion.mockResolvedValueOnce(stream);
    const onMessageComplete = vi.fn();

    renderAssistantChat(
      <AssistantChat model="test-model" workspace="default" onMessageComplete={onMessageComplete} />
    );

    await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Think');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    await waitFor(() =>
      expect(onMessageComplete).toHaveBeenCalledWith(
        expect.objectContaining({ chunkCount: 0, completionTokens: 1 })
      )
    );
    expect(onMessageComplete.mock.calls[0][0].tokensPerSec).toBeGreaterThan(0);
  });

  it('groups streamed reasoning and tool calls and hands tool calls to the part component', async () => {
    mocks.createChatCompletion.mockResolvedValueOnce(createWorkStream());

    renderAssistantChat(
      <AssistantChat
        model="test-model"
        workspace="default"
        toolCallPartComponent={ToolCallIdPart}
      />
    );

    await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Weather?');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    expect(await screen.findByText('It is sunny.')).toBeInTheDocument();
    const group = screen.getByTestId('assistant-work-group');
    expect(within(group).getByTestId('tool-part')).toHaveTextContent('search:call_a');
    expect(within(group).getByTestId('assistant-work-thought')).toHaveTextContent('Plan.');
    expect(within(group).getByTestId('assistant-work-group-label')).toHaveTextContent(
      'Ran 1 tool call'
    );
  });

  it('renders agent steps live as plain rows, with a subagent’s steps in its own group', async () => {
    const sub = { agent: 'researcher', agent_id: 'run-1' };
    mocks.createChatCompletion.mockResolvedValueOnce(
      createStream(
        stepChunk({
          id: 'm1',
          kind: 'model',
          name: 'nemotron',
          status: 'succeeded',
          duration_ms: 900,
        }),
        stepChunk({ id: 't1', kind: 'tool', name: 'task', status: 'running' }),
        stepChunk({
          id: 'm2',
          kind: 'model',
          name: 'nemotron',
          status: 'succeeded',
          ...sub,
        }),
        stepChunk({
          id: 't2',
          kind: 'tool',
          name: 'lookup',
          status: 'failed',
          error_type: 'ToolException',
          ...sub,
        }),
        stepChunk({
          id: 't1',
          kind: 'tool',
          name: 'task',
          status: 'succeeded',
          duration_ms: 42_000,
        }),
        createCompletionChunk('Found it.'),
        createFinishChunk('stop')
      )
    );

    renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);

    await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Research');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    expect(await screen.findByText('Found it.')).toBeInTheDocument();
    const group = screen.getByTestId('assistant-work-group');
    expect(within(group).getByTestId('assistant-work-group-label')).toHaveTextContent(
      'Ran 2 tool calls'
    );
    const steps = within(group).getAllByTestId('assistant-work-agent-step');
    expect(steps[0]).toHaveTextContent('Model nemotron thought · 900ms');
    for (const step of steps) {
      expect(within(step).getByTestId('nv-collapsible-trigger')).toHaveAttribute(
        'aria-disabled',
        'true'
      );
    }
    const subagent = within(group).getByTestId('assistant-work-subagent');
    expect(within(subagent).getAllByTestId('nv-collapsible-trigger')[0]).toHaveTextContent(
      'researcher · Ran 1 tool call'
    );
    expect(within(subagent).getByTestId('assistant-work-step-failed')).toHaveTextContent(
      'Failed (ToolException)'
    );
  });

  it('warns when an agent finishes after steps without an answer', async () => {
    mocks.createChatCompletion.mockResolvedValueOnce(
      createStream(
        stepChunk({ id: 't1', kind: 'tool', name: 'search', status: 'succeeded' }),
        createFinishChunk('stop')
      )
    );

    renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);

    await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Search');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    expect(
      await screen.findByText('The model finished without returning a response.')
    ).toBeInTheDocument();
  });

  it('keeps the work group open while the reply runs, then collapses it', async () => {
    const finish = createDeferred();
    mocks.createChatCompletion.mockResolvedValueOnce(createWorkStream(finish.promise));

    renderAssistantChat(
      <AssistantChat
        model="test-model"
        workspace="default"
        toolCallPartComponent={ToolCallIdPart}
      />
    );

    await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Weather?');
    await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

    expect(await screen.findByTestId('tool-part')).toBeVisible();
    expect(screen.getByTestId('assistant-work-group')).toHaveAttribute('open');
    expect(screen.getByTestId('assistant-work-group-label')).toHaveTextContent('Thinking…');

    finish.resolve();

    expect(await screen.findByText('It is sunny.')).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId('assistant-work-group')).not.toHaveAttribute('open')
    );
    expect(screen.getByTestId('assistant-work-group-label')).toHaveTextContent('Ran 1 tool call');
  });

  it('keeps the reader’s toggle of the work group during and after the run', async () => {
    const user = userEvent.setup();
    const finish = createDeferred();
    mocks.createChatCompletion.mockResolvedValueOnce(createWorkStream(finish.promise));

    renderAssistantChat(
      <AssistantChat
        model="test-model"
        workspace="default"
        toolCallPartComponent={ToolCallIdPart}
      />
    );

    await user.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Weather?');
    await user.click(screen.getByRole('button', { name: /Submit/i }));
    await screen.findByTestId('tool-part');

    await user.click(screen.getByTestId('assistant-work-group-label'));
    expect(screen.getByTestId('assistant-work-group')).not.toHaveAttribute('open');

    await user.click(screen.getByTestId('assistant-work-group-label'));
    expect(screen.getByTestId('assistant-work-group')).toHaveAttribute('open');

    finish.resolve();

    expect(await screen.findByText('It is sunny.')).toBeInTheDocument();
    expect(screen.getByTestId('assistant-work-group')).toHaveAttribute('open');
  });

  it('keeps the reader’s toggle when the runtime reshapes the reply on completion', async () => {
    const user = userEvent.setup();
    const { rerender } = renderAssistantChat(
      <ControlledAssistantChatThread
        isRunning
        messages={[
          {
            id: 'assistant-reply',
            role: 'assistant',
            content: [
              { type: 'text', text: 'Let me check.' },
              { type: 'tool-call', toolCallId: 'call_a', toolName: 'search', args: {} },
            ],
            status: { type: 'running' },
          },
        ]}
      />
    );

    await user.click(screen.getByTestId('assistant-work-group-label'));
    await user.click(screen.getByTestId('assistant-work-group-label'));
    expect(screen.getByTestId('assistant-work-group')).toHaveAttribute('open');

    rerender(
      withProviders(
        <ControlledAssistantChatThread
          messages={[
            {
              id: 'assistant-reply',
              role: 'assistant',
              content: [
                createCollapsedDetailsPart('worked for 42s'),
                { type: 'text', text: 'It is sunny.' },
              ],
              status: { type: 'complete', reason: 'stop' },
            },
          ]}
        />
      )
    );

    await waitFor(() =>
      expect(screen.getByTestId('assistant-work-group-label')).toHaveTextContent(
        'Ran 1 tool call · worked for 42s'
      )
    );
    expect(screen.getByTestId('assistant-work-group')).toHaveAttribute('open');
  });

  it.each([
    { label: 'worked for 42s', expected: 'Ran 1 tool call · worked for 42s' },
    { label: 'worked for unknown', expected: 'Ran 1 tool call' },
    { label: 'Work details', expected: 'Ran 1 tool call' },
  ])('labels saved work details "$label" as "$expected"', ({ label, expected }) => {
    renderAssistantChat(
      <ControlledAssistantChatThread
        messages={[
          {
            id: 'assistant-reply',
            role: 'assistant',
            content: [createCollapsedDetailsPart(label), { type: 'text', text: 'It is sunny.' }],
            status: { type: 'complete', reason: 'stop' },
          },
        ]}
      />
    );

    expect(screen.getByTestId('assistant-work-group-label')).toHaveTextContent(
      new RegExp(`^${expected}$`)
    );
    expect(screen.getByTestId('assistant-work-group')).not.toHaveAttribute('open');
  });

  it(
    'clears the current thread',
    async () => {
      renderAssistantChat(
        <AssistantChat
          model="test-model"
          initialMessages={[
            {
              role: 'user',
              content: [{ type: 'text', text: 'Existing message' }],
            },
          ]}
        />
      );

      expect(screen.getByText('Existing message')).toBeInTheDocument();

      await userEvent.click(screen.getByRole('button', { name: /Reset/i }));

      expect(screen.queryByText('Existing message')).not.toBeInTheDocument();
      expect(screen.getByText('Ready')).toBeInTheDocument();
    },
    interactionTimeoutMs
  );

  it(
    'notifies the parent when the thread is reset',
    async () => {
      const onReset = vi.fn();
      renderAssistantChat(<AssistantChat model="test-model" onReset={onReset} />);

      await userEvent.click(screen.getByRole('button', { name: /Reset/i }));

      expect(onReset).toHaveBeenCalledTimes(1);
    },
    interactionTimeoutMs
  );

  it('shows copy and regenerate message actions by default', () => {
    renderAssistantChat(
      <AssistantChat
        model="test-model"
        initialMessages={[
          {
            role: 'user',
            content: [{ type: 'text', text: 'Existing prompt' }],
          },
          {
            role: 'assistant',
            content: [{ type: 'text', text: 'Existing response' }],
            status: { type: 'complete', reason: 'stop' },
          },
        ]}
      />
    );

    const assistantMessage = screen
      .getAllByTestId('assistant-chat-message')
      .find((message) => message.getAttribute('data-testspeaker') === 'assistant');
    if (!assistantMessage) {
      throw new Error('Expected assistant message');
    }

    expect(screen.getByText('Existing prompt')).toBeInTheDocument();
    expect(screen.getByText('Existing response')).toBeInTheDocument();
    const actions = within(within(assistantMessage).getByTestId('assistant-chat-message-actions'));
    expect(
      actions.getAllByRole('button').map((button) => button.getAttribute('aria-label'))
    ).toEqual(['Copy message', 'Regenerate response']);
    expect(screen.getByRole('button', { name: /Edit message/i })).toBeInTheDocument();
    expect(
      within(assistantMessage).queryByTestId('assistant-chat-message-surface')
    ).not.toBeInTheDocument();
  });

  it('can hide assistant copy and regenerate message actions', () => {
    renderAssistantChat(<StaticAssistantChatThread hideAssistantMessageActions />);

    const assistantMessage = screen
      .getAllByTestId('assistant-chat-message')
      .find((message) => message.getAttribute('data-testspeaker') === 'assistant');
    if (!assistantMessage) {
      throw new Error('Expected assistant message');
    }

    expect(screen.getByText('Existing prompt')).toBeInTheDocument();
    expect(screen.getByText('Existing response')).toBeInTheDocument();
    expect(
      within(assistantMessage).queryByRole('button', { name: /Copy message/i })
    ).not.toBeInTheDocument();
    expect(
      within(assistantMessage).queryByRole('button', { name: /Regenerate response/i })
    ).not.toBeInTheDocument();
    expect(
      within(assistantMessage).queryByTestId('assistant-chat-message-actions')
    ).not.toBeInTheDocument();
    expect(
      within(assistantMessage).queryByTestId('assistant-chat-running-indicator')
    ).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Edit message/i })).toBeInTheDocument();
  });

  it('renders tool-only assistant messages without the assistant response surface', () => {
    renderAssistantChat(
      <StaticAssistantChatThread
        hideAssistantMessageActions
        messages={[
          {
            role: 'assistant',
            content: [
              {
                type: 'tool-call',
                toolCallId: 'toolu_read',
                toolName: 'Read',
                args: { file_path: 'README.md' },
              },
            ],
            status: { type: 'complete', reason: 'stop' },
          },
        ]}
        toolCallPartComponent={({ toolName }) => (
          <div data-testid="assistant-chat-tool-pill">{toolName}</div>
        )}
      />
    );

    const assistantMessage = screen.getByTestId('assistant-chat-message');

    expect(within(assistantMessage).getByTestId('assistant-chat-tool-pill')).toHaveTextContent(
      'Read'
    );
    expect(
      within(assistantMessage).queryByTestId('assistant-chat-message-surface')
    ).not.toBeInTheDocument();
  });

  it('renders streamed text and tool-call parts as separate message blocks', () => {
    renderAssistantChat(
      <StaticAssistantChatThread
        hideAssistantMessageActions
        messages={[
          {
            role: 'assistant',
            content: [
              { type: 'text', text: 'I will inspect the repository.' },
              {
                type: 'tool-call',
                toolCallId: 'toolu_read',
                toolName: 'Read',
                args: { file_path: 'README.md' },
              },
              { type: 'text', text: 'I found the relevant file.' },
            ],
            status: { type: 'running' },
          },
        ]}
        toolCallPartComponent={({ toolName }) => (
          <div data-testid="assistant-chat-tool-pill">{toolName}</div>
        )}
      />
    );

    const assistantMessage = screen.getByTestId('assistant-chat-message');
    const textBlocks = within(assistantMessage).getAllByTestId('chat-message-content-text');
    const toolCall = within(assistantMessage).getByTestId('assistant-chat-tool-pill');

    expect(textBlocks).toHaveLength(2);
    expect(textBlocks[0]).toHaveTextContent('I will inspect the repository.');
    expect(textBlocks[1]).toHaveTextContent('I found the relevant file.');
    expect(toolCall).toHaveTextContent('Read');
    for (const textBlock of textBlocks) {
      expect(within(textBlock).queryByTestId('assistant-chat-tool-pill')).not.toBeInTheDocument();
    }
  });

  it('shows the running skeleton without an empty assistant response surface', () => {
    renderAssistantChat(
      <StaticAssistantChatThread
        hideAssistantMessageActions
        isRunning
        messages={[
          {
            role: 'assistant',
            content: [{ type: 'text', text: '' }],
            status: { type: 'running' },
          },
        ]}
      />
    );

    const assistantMessage = screen.getByTestId('assistant-chat-message');

    expect(
      within(assistantMessage).queryByTestId('assistant-chat-message-surface')
    ).not.toBeInTheDocument();
    expect(
      within(assistantMessage).getByTestId('assistant-chat-running-indicator')
    ).toBeInTheDocument();
    expect(within(assistantMessage).getByTestId('assistant-chat-skeleton')).toBeInTheDocument();
  });

  it('hides an empty text surface while a tool is running', () => {
    renderAssistantChat(
      <StaticAssistantChatThread
        hideAssistantMessageActions
        isRunning
        messages={[
          {
            role: 'assistant',
            content: [
              { type: 'text', text: '  \n' },
              {
                type: 'tool-call',
                toolCallId: 'toolu_read',
                toolName: 'Read',
                args: { file_path: 'README.md' },
              },
            ],
            status: { type: 'running' },
          },
        ]}
        toolCallPartComponent={({ toolName }) => (
          <div data-testid="assistant-chat-tool-pill">{toolName}</div>
        )}
      />
    );

    const assistantMessage = screen.getByTestId('assistant-chat-message');

    expect(within(assistantMessage).getByTestId('assistant-chat-tool-pill')).toHaveTextContent(
      'Read'
    );
    expect(
      within(assistantMessage).queryByTestId('assistant-chat-message-surface')
    ).not.toBeInTheDocument();
    expect(within(assistantMessage).getByTestId('assistant-chat-skeleton')).toBeInTheDocument();
  });

  it('offers an enabled add-image affordance for a vision model when enabled', () => {
    renderAssistantChat(
      <AssistantChat model="test-vision-model" workspace="default" enableImageAttachments />
    );

    const addImageButton = screen.getByRole('button', { name: /Add image/i });
    expect(addImageButton).toBeInTheDocument();
    expect(addImageButton).toBeEnabled();
  });

  it('hides the add-image affordance when image attachments are disabled', () => {
    renderAssistantChat(
      <AssistantChat model="test-vision-model" workspace="default" enableImageAttachments={false} />
    );

    expect(screen.queryByRole('button', { name: /Add image/i })).not.toBeInTheDocument();
  });

  it('hides the add-image affordance for a non-vision model even when enabled', () => {
    renderAssistantChat(
      <AssistantChat model="test-model" workspace="default" enableImageAttachments />
    );

    expect(screen.queryByRole('button', { name: /Add image/i })).not.toBeInTheDocument();
  });

  it('disables the add-image affordance when the chat is disabled', () => {
    renderAssistantChat(
      <AssistantChat
        model="test-vision-model"
        workspace="default"
        enableImageAttachments
        disabled
      />
    );

    expect(screen.getByRole('button', { name: /Add image/i })).toBeDisabled();
  });

  it('renders image content parts in a user message', () => {
    const imageUrl = 'data:image/png;base64,AAAA';
    renderAssistantChat(
      <AssistantChat
        model="test-model"
        initialMessages={[
          {
            role: 'user',
            content: [
              { type: 'text', text: 'Look at this' },
              { type: 'image', image: imageUrl },
            ],
          },
        ]}
      />
    );

    expect(screen.getByText('Look at this')).toBeInTheDocument();
    const image = screen.getByRole('img', { name: /Attached image/i });
    expect(image).toHaveAttribute('src', imageUrl);
  });

  it('seeds the edit composer with the original image attachment', async () => {
    const imageUrl = 'data:image/png;base64,AAAA';
    renderAssistantChat(
      <AssistantChat
        model="test-vision-model"
        workspace="default"
        enableImageAttachments
        initialMessages={[
          {
            role: 'user',
            content: [
              { type: 'text', text: 'Look at this' },
              { type: 'image', image: imageUrl },
            ],
          },
          {
            role: 'assistant',
            content: [{ type: 'text', text: 'Nice picture' }],
            status: { type: 'complete', reason: 'stop' },
          },
        ]}
      />
    );

    await userEvent.click(screen.getByRole('button', { name: /Edit message/i }));

    const editComposer = screen.getByTestId('assistant-chat-edit-composer');
    expect(within(editComposer).getByRole('textbox', { name: /Edit message/i })).toHaveValue(
      'Look at this'
    );
    expect(within(editComposer).getByRole('img')).toHaveAttribute('src', imageUrl);
    expect(within(editComposer).getByRole('button', { name: /Remove/i })).toBeInTheDocument();
  });

  it('renders composer override content in place of the prompt input', () => {
    renderAssistantChat(
      <AssistantChat
        model="test-model"
        workspace="default"
        composerOverride={<div>Approval required</div>}
      />
    );

    expect(screen.getByText('Approval required')).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: /Task prompt/i })).not.toBeInTheDocument();
  });

  it(
    'edits a user message and re-runs inference with the edited prompt',
    async () => {
      const user = userEvent.setup({ delay: null });
      mocks.createChatCompletion
        .mockResolvedValueOnce(createCompletion('Original response.'))
        .mockResolvedValueOnce(createCompletion('Edited response.'));

      renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);

      await user.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Original prompt');
      await user.click(screen.getByRole('button', { name: /Submit/i }));

      expect(await screen.findByText('Original response.')).toBeInTheDocument();

      await user.click(screen.getByRole('button', { name: /Edit message/i }));
      const editInput = screen.getByRole('textbox', { name: /Edit message/i });
      expect(editInput).toHaveValue('Original prompt');
      expect(editInput.tagName).toBe('TEXTAREA');

      await user.clear(editInput);
      await user.type(editInput, 'Edited prompt');
      await user.click(screen.getByRole('button', { name: /Save edit/i }));

      expect(await screen.findByText('Edited response.')).toBeInTheDocument();
      expect(screen.getByText('Edited prompt')).toBeInTheDocument();
      expect(screen.queryByText('Original prompt')).not.toBeInTheDocument();
      expect(screen.queryByText('Original response.')).not.toBeInTheDocument();

      await waitFor(() => expect(mocks.createChatCompletion).toHaveBeenCalledTimes(2));
      expect(mocks.createChatCompletion).toHaveBeenLastCalledWith(
        expect.objectContaining({
          model: 'test-model',
          workspace: 'default',
          stream: true,
          messages: [{ role: 'user', content: 'Edited prompt' }],
        })
      );
    },
    interactionTimeoutMs
  );

  it(
    'stops a hanging stream when stop is clicked',
    async () => {
      const user = userEvent.setup({ delay: null });
      const stream = createHangingStream('0 this is an example response');
      const abortSpy = vi.spyOn(stream.controller, 'abort');
      mocks.createChatCompletion.mockResolvedValueOnce(stream);

      renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);

      await user.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Hang forever');
      await user.click(screen.getByRole('button', { name: /Submit/i }));

      expect(await screen.findByText('0 this is an example response')).toBeInTheDocument();
      const stopButton = screen.getByRole('button', { name: /Stop/i });
      expect(stopButton).toBeEnabled();

      await user.click(stopButton);

      await waitFor(() => expect(abortSpy).toHaveBeenCalledTimes(1));
      await waitFor(() =>
        expect(screen.queryByRole('button', { name: /Stop/i })).not.toBeInTheDocument()
      );
      expect(screen.getByRole('button', { name: /Submit/i })).toBeInTheDocument();
      expect(screen.getByText('0 this is an example response')).toBeInTheDocument();
    },
    interactionTimeoutMs
  );

  it(
    'can hide the running indicator while a stream is pending',
    async () => {
      const user = userEvent.setup({ delay: null });
      const stream = createHangingStream('Waiting for user input.');
      mocks.createChatCompletion.mockResolvedValueOnce(stream);

      renderAssistantChat(
        <AssistantChat model="test-model" workspace="default" showRunningIndicator={false} />
      );

      await user.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Need input');
      await user.click(screen.getByRole('button', { name: /Submit/i }));

      expect(await screen.findByText('Waiting for user input.')).toBeInTheDocument();
      expect(screen.queryByTestId('assistant-chat-skeleton')).not.toBeInTheDocument();

      await user.click(screen.getByRole('button', { name: /Stop/i }));
    },
    interactionTimeoutMs
  );

  it(
    'aborts a pending completion request when stop is clicked',
    async () => {
      const user = userEvent.setup({ delay: null });
      let requestSignal: AbortSignal | undefined;
      const abortError = new Error('aborted');
      abortError.name = 'AbortError';

      mocks.createChatCompletion.mockImplementationOnce((request: CompletionRequestWithSignal) => {
        requestSignal = request.signal;

        return new Promise<ChatCompletion>((_resolve, reject) => {
          request.signal?.addEventListener('abort', () => reject(abortError), { once: true });
        });
      });

      renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);

      await user.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Hang before stream');
      await user.click(screen.getByRole('button', { name: /Submit/i }));

      await waitFor(() => expect(requestSignal).toBeDefined());
      expect(requestSignal?.aborted).toBe(false);

      // Wait for isRunning to be reflected in the DOM before clicking Stop.
      await user.click(await screen.findByRole('button', { name: /Stop/i }));

      await waitFor(() => expect(requestSignal?.aborted).toBe(true));
      await waitFor(() =>
        expect(screen.queryByRole('button', { name: /Stop/i })).not.toBeInTheDocument()
      );
      expect(screen.queryByText('aborted')).not.toBeInTheDocument();
    },
    interactionTimeoutMs
  );

  it(
    'explains a recognised failure in the error banner and keeps the raw error behind details',
    async () => {
      const user = userEvent.setup({ delay: null });
      const retired =
        "RuntimeError: internal error: APIStatusError: Error code: 410 - {'detail': 'The model \\'acme/old-model\\' has reached its end of life on 2026-09-01T09:00:00Z'}";
      mocks.createChatCompletion.mockRejectedValueOnce(new Error(retired));

      renderAssistantChat(
        <AssistantChat model="test-model" workspace="default" describeError={describeChatError} />
      );
      await user.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'hello');
      await user.click(screen.getByRole('button', { name: /Submit/i }));

      const banner = await screen.findByTestId('assistant-chat-error-banner');
      expect(banner).toHaveTextContent(/The model "acme\/old-model" has been retired\./);
      expect(banner).not.toHaveTextContent(/APIStatusError/);
      expect(within(banner).queryByRole('button')).not.toBeInTheDocument();
      expect(screen.queryByTestId('assistant-chat-message-surface')).not.toBeInTheDocument();
      expect(
        screen.queryByText('There was an error generating a response.')
      ).not.toBeInTheDocument();

      const details = screen.getByTestId('assistant-chat-error-details');
      expect(banner).not.toContainElement(details);
      await user.click(within(details).getByText('Show details'));
      expect(details).toHaveTextContent(/APIStatusError: Error code: 410/);
      expect(screen.getAllByText(/APIStatusError: Error code: 410/)).toHaveLength(1);

      await user.click(within(details).getByText('Hide details'));
      expect(within(details).getByText('Show details')).toBeInTheDocument();
    },
    interactionTimeoutMs
  );

  it(
    'shows the generic line in the error banner when no rule matches',
    async () => {
      const user = userEvent.setup({ delay: null });
      mocks.createChatCompletion.mockRejectedValueOnce(new Error('Something nobody mapped'));

      renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);
      await user.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'hello');
      await user.click(screen.getByRole('button', { name: /Submit/i }));

      const banner = await screen.findByTestId('assistant-chat-error-banner');
      expect(banner).toHaveTextContent('There was an error generating a response.');
      expect(screen.getByTestId('assistant-chat-error-details')).toBeInTheDocument();
    },
    interactionTimeoutMs
  );

  it('omits the details row when a failed reply carries no raw error', async () => {
    renderAssistantChat(
      <StaticAssistantChatThread
        messages={[
          { role: 'user', content: [{ type: 'text', text: 'hello' }] },
          {
            role: 'assistant',
            content: [{ type: 'text', text: 'There was an error generating a response.' }],
            status: { type: 'incomplete', reason: 'error' },
          },
        ]}
      />
    );

    const banner = await screen.findByTestId('assistant-chat-error-banner');
    expect(banner).toHaveTextContent('There was an error generating a response.');
    expect(screen.queryByTestId('assistant-chat-error-details')).not.toBeInTheDocument();
  });

  it.each([
    {
      outcome: 'copied',
      writeText: () => Promise.resolve(),
      toast: 'Successfully copied to clipboard!',
    },
    {
      outcome: 'blocked',
      writeText: () => Promise.reject(new Error('denied')),
      toast: 'Error copying text to clipboard',
    },
  ])(
    'copies the raw error from the details row when the clipboard is $outcome',
    async ({ writeText, toast }) => {
      const user = userEvent.setup({ delay: null });
      const writeTextMock = vi.fn(writeText);
      vi.spyOn(navigator, 'clipboard', 'get').mockReturnValue({
        writeText: writeTextMock,
      } as unknown as Clipboard);
      vi.spyOn(console, 'error').mockImplementation(() => undefined);
      renderAssistantChat(
        <StaticAssistantChatThread
          messages={[
            { role: 'user', content: [{ type: 'text', text: 'hello' }] },
            {
              role: 'assistant',
              content: [{ type: 'text', text: 'There was an error generating a response.' }],
              status: { type: 'incomplete', reason: 'error', error: '502 Bad Gateway' },
            },
          ]}
        />
      );

      const details = await screen.findByTestId('assistant-chat-error-details');
      await user.click(within(details).getByText('Show details'));
      await user.click(within(details).getByRole('button', { name: 'Copy' }));

      expect(writeTextMock).toHaveBeenCalledWith('502 Bad Gateway');
      expect(await screen.findByText(toast)).toBeInTheDocument();
    }
  );

  it(
    'offers Regenerate response on a failed reply instead of an action in the banner',
    async () => {
      const user = userEvent.setup({ delay: null });
      mocks.createChatCompletion.mockRejectedValueOnce(
        new Error('RuntimeError: internal error: APIStatusError: Error code: 429 - rate limited')
      );

      renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);
      await user.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'hello');
      await user.click(screen.getByRole('button', { name: /Submit/i }));

      await screen.findByTestId('assistant-chat-error-banner');
      const actions = screen.getByTestId('assistant-chat-message-actions');
      expect(
        within(actions).getByRole('button', { name: /Regenerate response/i })
      ).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Copy error' })).not.toBeInTheDocument();
    },
    interactionTimeoutMs
  );

  it(
    'renders the partial answer of a failed run as markdown and only the explanation in the banner',
    async () => {
      const user = userEvent.setup({ delay: null });
      const raw = 'Connection to NeMo Assistant was interrupted.';
      renderAssistantChat(
        <StaticAssistantChatThread
          messages={[
            { role: 'user', content: [{ type: 'text', text: 'Create a guardrail' }] },
            {
              role: 'assistant',
              content: [
                { type: 'text', text: '## Partial findings\n\nI inspected the configuration.' },
                { type: 'text', text: 'NeMo Assistant stopped before completing.' },
              ],
              status: { type: 'incomplete', reason: 'error', error: raw },
            },
          ]}
        />
      );

      const surface = await screen.findByTestId('assistant-chat-message-surface');
      expect(
        within(surface).getByRole('heading', { name: 'Partial findings' })
      ).toBeInTheDocument();
      expect(surface).toHaveTextContent('I inspected the configuration.');
      expect(surface).not.toHaveTextContent('NeMo Assistant stopped before completing.');

      const banner = screen.getByTestId('assistant-chat-error-banner');
      expect(banner).toHaveTextContent(/^NeMo Assistant stopped before completing\.$/);

      const details = screen.getByTestId('assistant-chat-error-details');
      await user.click(within(details).getByText('Show details'));
      expect(details).toHaveTextContent(raw);
      expect(screen.getAllByText(raw)).toHaveLength(1);
    },
    interactionTimeoutMs
  );

  it('keeps an earlier part that matches the explanation word for word in the reply', async () => {
    const explanation = 'NeMo Assistant stopped before completing.';
    renderAssistantChat(
      <StaticAssistantChatThread
        messages={[
          { role: 'user', content: [{ type: 'text', text: 'Quote the failure line' }] },
          {
            role: 'assistant',
            content: [
              { type: 'text', text: explanation },
              { type: 'text', text: explanation },
            ],
            status: { type: 'incomplete', reason: 'error', error: 'interrupted' },
          },
        ]}
      />
    );

    const surface = await screen.findByTestId('assistant-chat-message-surface');
    expect(surface).toHaveTextContent(explanation);
    expect(screen.getByTestId('assistant-chat-error-banner')).toHaveTextContent(explanation);
  });

  it(
    'leaves a recognisable failure unexplained when the surface passes no describeError',
    async () => {
      const user = userEvent.setup({ delay: null });
      mocks.createChatCompletion.mockRejectedValueOnce(
        new Error("APIStatusError: Error code: 410 - {'detail': 'gone'}")
      );

      renderAssistantChat(<AssistantChat model="test-model" workspace="default" />);
      await user.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'hello');
      await user.click(screen.getByRole('button', { name: /Submit/i }));

      const banner = await screen.findByTestId('assistant-chat-error-banner');
      expect(banner).toHaveTextContent('There was an error generating a response.');
      expect(banner).not.toHaveTextContent(/APIStatusError: Error code: 410/);
    },
    interactionTimeoutMs
  );

  it(
    'aborts the in-flight completion on unmount',
    async () => {
      mocks.createChatCompletion.mockImplementationOnce(() => new Promise(() => {}));
      const { unmount } = renderAssistantChat(
        <AssistantChat model="test-model" workspace="default" />
      );

      await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Hello model');
      await userEvent.click(screen.getByRole('button', { name: /Submit/i }));
      await waitFor(() => expect(mocks.createChatCompletion).toHaveBeenCalled());
      const request = mocks.createChatCompletion.mock.calls[0]?.[0] as CompletionRequestWithSignal;
      expect(request.signal?.aborted).toBe(false);

      unmount();

      expect(request.signal?.aborted).toBe(true);
    },
    interactionTimeoutMs
  );

  it(
    'embeds only the latest message for an embedding model',
    async () => {
      mocks.createChatCompletion.mockClear();
      mocks.createEmbedding.mockResolvedValue({
        object: 'list',
        model: 'nv-embed-v1',
        data: [{ object: 'embedding', index: 0, embedding: Array(1024).fill(0.25) }],
        usage: { prompt_tokens: 3, total_tokens: 3 },
      });
      renderAssistantChat(
        <AssistantChat
          model="nv-embed-v1"
          workspace="default"
          modelType="embedding"
          initialMessages={[{ role: 'user', content: 'Earlier text' }]}
        />
      );

      await userEvent.type(screen.getByRole('textbox', { name: /Task prompt/i }), 'Embed me');
      await userEvent.click(screen.getByRole('button', { name: /Submit/i }));

      expect(await screen.findByText('1024-dimension embedding')).toBeInTheDocument();
      expect(mocks.createEmbedding).toHaveBeenCalledWith(
        expect.objectContaining({ model: 'nv-embed-v1', workspace: 'default', input: 'Embed me' })
      );
      expect(mocks.createChatCompletion).not.toHaveBeenCalled();
    },
    interactionTimeoutMs
  );
});
