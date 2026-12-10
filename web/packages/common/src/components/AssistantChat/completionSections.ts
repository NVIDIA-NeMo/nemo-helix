// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ThreadAssistantMessagePart } from '@assistant-ui/react';
import {
  createAssistantToolCallPart,
  toAssistantToolArgs,
} from '@nemo/common/src/components/AssistantChat/toolParts';
import type {
  AgentReasoning,
  AgentToolProgress,
  AgentToolProgressArtifact,
} from '@nemo/common/src/components/AssistantChat/types';
import type { ChatCompletionChunk } from 'openai/resources/index.mjs';

type ToolCallDelta = ChatCompletionChunk.Choice.Delta.ToolCall;
type ToolCallPart = Extract<ThreadAssistantMessagePart, { type: 'tool-call' }>;

export interface CompletionDeltaParts {
  readonly agentReasoning?: AgentReasoning;
  readonly progress?: AgentToolProgress;
  readonly reasoning?: string;
  readonly text?: string;
  readonly toolCalls?: readonly ToolCallDelta[];
}

const isToolCallPart = (part: ThreadAssistantMessagePart): part is ToolCallPart =>
  part.type === 'tool-call';

const parseToolArgs = (argsText: string): unknown => {
  try {
    return JSON.parse(argsText) as unknown;
  } catch {
    // Arguments stream as partial JSON; keep them empty until the payload parses.
    return {};
  }
};

const appendReasoning = (
  parts: ThreadAssistantMessagePart[],
  reasoning: string
): ThreadAssistantMessagePart[] => {
  const last = parts.at(-1);
  if (last?.type === 'reasoning' && !last.parentId) {
    parts[parts.length - 1] = { ...last, text: last.text + reasoning };
    return parts;
  }
  return [...parts, { type: 'reasoning', text: reasoning }];
};

const subagentParentId = (agentId?: string, agent?: string): string | undefined =>
  agentId && agent ? `${agentId}:${agent}` : undefined;

const appendAgentReasoning = (
  parts: ThreadAssistantMessagePart[],
  { agent, agent_id, text }: AgentReasoning
): ThreadAssistantMessagePart[] => {
  const parentId = subagentParentId(agent_id, agent);
  const last = parts.at(-1);
  if (last?.type === 'reasoning' && last.parentId === parentId) {
    parts[parts.length - 1] = { ...last, text: `${last.text}\n\n${text}` };
    return parts;
  }
  return [...parts, { type: 'reasoning', text, parentId }];
};

const appendText = (
  parts: ThreadAssistantMessagePart[],
  text: string
): ThreadAssistantMessagePart[] => {
  const last = parts.at(-1);
  if (last?.type === 'text') {
    parts[parts.length - 1] = { ...last, text: last.text + text };
    return parts;
  }
  return [...parts, { type: 'text', text }];
};

// OpenAI streams each tool call as fragments keyed by `index`; only the first fragment carries
// the id and name, so later fragments are matched to the index-th tool-call part.
const appendToolCall = (
  parts: ThreadAssistantMessagePart[],
  { index, id, function: fn }: ToolCallDelta
): ThreadAssistantMessagePart[] => {
  const existing = parts.filter(isToolCallPart)[index];
  if (!existing) {
    const argsText = fn?.arguments ?? '';
    return [
      ...parts,
      createAssistantToolCallPart({
        argsText,
        input: parseToolArgs(argsText),
        toolCallId: id || `tool-call-${index}`,
        toolName: fn?.name || 'tool',
      }),
    ];
  }

  const argsText = existing.argsText + (fn?.arguments ?? '');
  parts[parts.indexOf(existing)] = createAssistantToolCallPart({
    argsText,
    input: parseToolArgs(argsText),
    toolCallId: existing.toolCallId,
    toolName: existing.toolName,
  });
  return parts;
};

const EMPTY_TOOL_RESULT = '(no output)';

const appendProgress = (
  parts: ThreadAssistantMessagePart[],
  progress: AgentToolProgress
): ThreadAssistantMessagePart[] => {
  const index = parts.findIndex((part) => isToolCallPart(part) && part.toolCallId === progress.id);
  const existing = index >= 0 ? parts[index] : undefined;
  const argsText =
    (existing?.type === 'tool-call' ? existing.argsText : undefined) ?? progress.arguments ?? '';
  const artifact: AgentToolProgressArtifact = { durationMs: progress.duration_ms };
  const part: ToolCallPart = {
    type: 'tool-call',
    toolCallId: progress.id,
    toolName: progress.name,
    args: toAssistantToolArgs(parseToolArgs(argsText)),
    argsText,
    artifact,
    parentId: subagentParentId(progress.agent_id, progress.agent),
    ...(progress.status !== 'running' && {
      result: progress.result || EMPTY_TOOL_RESULT,
      isError: progress.status === 'failed',
    }),
  };
  if (!existing) {
    return [...parts, part];
  }
  parts[index] = part;
  return parts;
};

/** Folds one chat-completion delta into the assistant message parts, in stream order. */
export const appendCompletionDeltaParts = (
  parts: readonly ThreadAssistantMessagePart[],
  { agentReasoning, progress, reasoning, text, toolCalls = [] }: CompletionDeltaParts
): readonly ThreadAssistantMessagePart[] => {
  let next = [...parts];
  if (agentReasoning) {
    next = appendAgentReasoning(next, agentReasoning);
  }
  if (progress) {
    next = appendProgress(next, progress);
  }
  if (reasoning) {
    next = appendReasoning(next, reasoning);
  }
  if (text) {
    next = appendText(next, text);
  }
  for (const toolCall of toolCalls) {
    next = appendToolCall(next, toolCall);
  }
  return next;
};
