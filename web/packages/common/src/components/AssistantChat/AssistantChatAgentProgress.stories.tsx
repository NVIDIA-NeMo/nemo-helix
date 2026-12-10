// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ThreadAssistantMessagePart, ThreadMessageLike } from '@assistant-ui/react';
import { AssistantChat } from '@nemo/common/src/components/AssistantChat';
import {
  appendCompletionDeltaParts,
  type CompletionDeltaParts,
} from '@nemo/common/src/components/AssistantChat/completionSections';
import {
  COMPLETE_STATUS,
  RUNNING_STATUS,
} from '@nemo/common/src/components/AssistantChat/constants';
import { TooltipProvider } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';

const SUBAGENT = { agent: 'researcher', agent_id: 'run-1' };

const RUNNING_DELTAS: readonly CompletionDeltaParts[] = [
  { reasoning: 'This needs fresh sources, so I will delegate the research.' },
  {
    progress: {
      id: 'task',
      name: 'task',
      status: 'running',
      arguments: '{"subagent_type":"researcher","description":"Find GPU pricing changes"}',
    },
  },
  { agentReasoning: { ...SUBAGENT, text: 'Start with a broad search, then read the notes.' } },
  {
    progress: {
      id: 'search',
      name: 'web_search',
      status: 'succeeded',
      arguments: '{"query":"GPU cloud pricing 2026"}',
      result: '8 results',
      duration_ms: 3200,
      ...SUBAGENT,
    },
  },
  {
    progress: {
      id: 'read',
      name: 'read_file',
      status: 'failed',
      arguments: '{"path":"notes.md"}',
      result: 'FileNotFoundError: notes.md',
      duration_ms: 40,
      ...SUBAGENT,
    },
  },
  {
    progress: {
      id: 'fetch',
      name: 'fetch_url',
      status: 'running',
      arguments: '{"url":"https://example.com/pricing"}',
      ...SUBAGENT,
    },
  },
];

const FINISHED_DELTAS: readonly CompletionDeltaParts[] = [
  ...RUNNING_DELTAS,
  {
    progress: {
      id: 'fetch',
      name: 'fetch_url',
      status: 'succeeded',
      result: 'Pricing page',
      duration_ms: 1800,
      ...SUBAGENT,
    },
  },
  {
    progress: {
      id: 'task',
      name: 'task',
      status: 'succeeded',
      result: 'Prices fell 12%.',
      duration_ms: 42_000,
    },
  },
  { text: 'GPU cloud prices fell about 12% this year.' },
];

const toParts = (deltas: readonly CompletionDeltaParts[]): ThreadAssistantMessagePart[] => [
  ...deltas.reduce<readonly ThreadAssistantMessagePart[]>(appendCompletionDeltaParts, []),
];

const meta = {
  title: 'UI/AssistantChat/Agent progress',
  decorators: [
    (Story) => (
      <TooltipProvider>
        <div className="h-[640px] max-w-[760px]">
          <Story />
        </div>
      </TooltipProvider>
    ),
  ],
  args: { running: true },
  render: ({ running }) => {
    const messages: readonly ThreadMessageLike[] = [
      { role: 'user', content: [{ type: 'text', text: 'How did GPU cloud prices change?' }] },
      {
        role: 'assistant',
        content: toParts(running ? RUNNING_DELTAS : FINISHED_DELTAS),
        status: running ? RUNNING_STATUS : COMPLETE_STATUS,
      },
    ];
    return (
      <AssistantChat
        key={String(running)}
        model="story-model"
        initialMessages={messages}
        disabled
      />
    );
  },
} satisfies Meta<{ running: boolean }>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Running: Story = {};

export const Finished: Story = { args: { running: false } };
