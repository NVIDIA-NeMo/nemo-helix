// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ThreadAssistantMessagePart } from '@assistant-ui/react';
import { parseAgentStep } from '@nemo/common/src/components/AssistantChat/completionMetrics';
import { appendCompletionDeltaParts } from '@nemo/common/src/components/AssistantChat/completionSections';
import {
  createAssistantThinkingPart,
  createAssistantToolCallPart,
  groupConsecutiveAssistantSubtleToolCalls,
} from '@nemo/common/src/components/AssistantChat/toolParts';
import { isPlainObject } from '@nemo/common/src/utils/isPlainObject';
import { logger } from '@nemo/common/src/utils/logger';

interface AssistantContentPart {
  id?: unknown;
  input?: unknown;
  type?: unknown;
  text?: unknown;
  name?: unknown;
  step?: unknown;
}

interface AssistantMessage {
  id?: unknown;
  content?: unknown;
}

interface AssistantStreamEvent {
  type?: unknown;
  message?: AssistantMessage;
}

const getContentParts = (event: AssistantStreamEvent): AssistantContentPart[] => {
  const content = event.message?.content;
  if (!Array.isArray(content)) {
    return [];
  }
  return content.filter(isPlainObject);
};

export const getAssistantPartsFromAssistantEvent = (
  event: unknown
): readonly ThreadAssistantMessagePart[] => {
  if (!isPlainObject(event) || event.type !== 'assistant') {
    return [];
  }

  const parts = getContentParts(event);
  const message = event.message;
  const messageId =
    isPlainObject(message) && typeof message.id === 'string' && message.id ? message.id : 'message';
  const assistantParts = parts
    .map((part, index): ThreadAssistantMessagePart | undefined => {
      if (part.type === 'text' && typeof part.text === 'string') {
        return part.text ? { type: 'text', text: part.text } : undefined;
      }
      if (part.type === 'reasoning' && typeof part.text === 'string') {
        return part.text.trim()
          ? createAssistantThinkingPart(part.text, `assistant-thinking-${messageId}-${index}`)
          : undefined;
      }
      if (part.type === 'nemo_step') {
        const step = parseAgentStep(part.step);
        return step && step.kind === 'tool' && step.status !== 'running'
          ? appendCompletionDeltaParts([], { step })[0]
          : undefined;
      }
      if (part.type === 'tool_use') {
        const toolName = typeof part.name === 'string' ? part.name : 'tool';

        const toolCallId =
          typeof part.id === 'string' && part.id
            ? part.id
            : `assistant-tool-${messageId}-${toolName}-${index}`;
        return createAssistantToolCallPart({
          input: part.input,
          toolCallId,
          toolName,
        });
      }
      return undefined;
    })
    .filter((part): part is ThreadAssistantMessagePart => part !== undefined);

  return groupConsecutiveAssistantSubtleToolCalls(assistantParts);
};

export const getAssistantTextFromAssistantEvent = (event: unknown): string => {
  const parts = getAssistantPartsFromAssistantEvent(event);
  return parts
    .map((part) => {
      if (part.type === 'text') {
        return part.text;
      }
      return '';
    })
    .join('');
};

export const parseJsonObject = (value: string): unknown => {
  if (!value) {
    return undefined;
  }
  try {
    return JSON.parse(value) as unknown;
  } catch (error) {
    logger.error('Failed to parse NeMo Assistant stream JSON', error);
    return undefined;
  }
};
