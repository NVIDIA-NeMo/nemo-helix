// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ThreadAssistantMessagePart } from '@assistant-ui/react';
import {
  createAssistantToolCallPart,
  toAssistantToolArgs,
} from '@nemo/common/src/components/AssistantChat/toolParts';
import type { AgentStep, AgentStepArtifact } from '@nemo/common/src/components/AssistantChat/types';
import type { ChatCompletionChunk } from 'openai/resources/index.mjs';

type ToolCallDelta = ChatCompletionChunk.Choice.Delta.ToolCall;
type ToolCallPart = Extract<ThreadAssistantMessagePart, { type: 'tool-call' }>;

export interface CompletionDeltaParts {
  readonly reasoning?: string;
  readonly step?: AgentStep;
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

// A subagent's parts stay together, so parallel subagents each render as one group.
const insertPart = (
  parts: ThreadAssistantMessagePart[],
  part: ToolCallPart | Extract<ThreadAssistantMessagePart, { type: 'reasoning' }>
): ThreadAssistantMessagePart[] => {
  const last = part.parentId
    ? parts.findLastIndex((other) => 'parentId' in other && other.parentId === part.parentId)
    : -1;
  return last < 0 ? [...parts, part] : parts.toSpliced(last + 1, 0, part);
};

const appendStep = (
  parts: ThreadAssistantMessagePart[],
  step: AgentStep
): ThreadAssistantMessagePart[] => {
  const index = parts.findIndex((part) => isToolCallPart(part) && part.toolCallId === step.id);
  const existing = parts[index];
  const argsText =
    (existing && isToolCallPart(existing) ? existing.argsText : step.arguments) ?? '';
  const parentId = step.agent_id ? `${step.agent_id}:${step.agent || 'subagent'}` : undefined;
  const artifact: AgentStepArtifact = { stepKind: step.kind, durationMs: step.duration_ms };
  const part: ToolCallPart = {
    type: 'tool-call',
    toolCallId: step.id,
    toolName: step.name,
    args: toAssistantToolArgs(parseToolArgs(argsText)),
    argsText,
    artifact,
    parentId,
    ...(step.status !== 'running' && {
      result: step.result ?? (step.kind === 'tool' ? EMPTY_TOOL_RESULT : ''),
      isError: step.status === 'failed',
    }),
  };
  const next = index < 0 ? insertPart(parts, part) : parts.with(index, part);
  return step.text ? insertPart(next, { type: 'reasoning', text: step.text, parentId }) : next;
};

/** Folds one chat-completion delta into the assistant message parts, in stream order. */
export const appendCompletionDeltaParts = (
  parts: readonly ThreadAssistantMessagePart[],
  { reasoning, step, text, toolCalls = [] }: CompletionDeltaParts
): readonly ThreadAssistantMessagePart[] => {
  let next = [...parts];
  if (step) {
    next = appendStep(next, step);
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
