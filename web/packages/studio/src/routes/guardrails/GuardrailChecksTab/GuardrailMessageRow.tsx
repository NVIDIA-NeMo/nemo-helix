// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ControlledSelect } from '@nemo/common/src/components/form/ControlledSelect';
import {
  KeyValueEditorDragHandle,
  type KeyValueEditorMove,
  KeyValueEditorRemoveButton,
  KeyValueEditorRow,
  KeyValueEditorRowMenu,
  TextArea,
} from '@nvidia/foundations-react-core';
import type { GuardrailCheckMessage } from '@studio/api/guardrail-checks/types';
import { type FC, useRef } from 'react';
import { type Control, type Path, useController } from 'react-hook-form';

/** RHF row shape for a single guardrail-check message. No collapse state — the body is always shown. */
export interface GuardrailMessageFormRow {
  rowId: number;
  role: GuardrailCheckMessage['role'];
  content: string;
}

export interface GuardrailCheckFormValues {
  messages: GuardrailMessageFormRow[];
}

/** Roles offered in the row's role dropdown (subset of the chat-completion roles). */
const ROLE_ITEMS: { value: string; children: string }[] = [
  { value: 'user', children: 'user' },
  { value: 'assistant', children: 'assistant' },
  { value: 'system', children: 'system' },
];

export interface GuardrailMessageRowProps {
  control: Control<GuardrailCheckFormValues>;
  index: number;
  count: number;
  onMove: (move: KeyValueEditorMove) => void;
  onDuplicate: () => void;
  onRemove: () => void;
}

/** One guardrail-check message: a role, a resizable text body, and its row actions. */
export const GuardrailMessageRow: FC<GuardrailMessageRowProps> = ({
  control,
  index,
  count,
  onMove,
  onDuplicate,
  onRemove,
}) => {
  const rolePath = `messages.${index}.role` as Path<GuardrailCheckFormValues>;
  const contentPath = `messages.${index}.content` as Path<GuardrailCheckFormValues>;
  const { field: content } = useController({ control, name: contentPath });
  const bodyRef = useRef<HTMLTextAreaElement>(null);
  const position = index + 1;

  // After a role is chosen the Select closes and restores focus to its trigger at an unknown tick.
  // Re-focus the message body across a short window so it wins whenever that restoration fires,
  // keeping the user in the typing flow.
  const focusBody = () => {
    let ticks = 0;
    const id = setInterval(() => {
      bodyRef.current?.focus();
      if (++ticks >= 8) {
        clearInterval(id);
      }
    }, 25);
  };

  return (
    <KeyValueEditorRow className="items-start" data-testid={`guardrail-check-message-${index}`}>
      <KeyValueEditorDragHandle className="mt-1.5" aria-label={`Move row ${position}`} />
      <ControlledSelect
        useControllerProps={{ control, name: rolePath }}
        items={ROLE_ITEMS}
        onChange={focusBody}
        hideError
        aria-label={`Role ${position}`}
      />
      <TextArea
        ref={(element) => {
          content.ref(element);
          bodyRef.current = element;
        }}
        name={content.name}
        value={typeof content.value === 'string' ? content.value : ''}
        onChange={content.onChange}
        onBlur={content.onBlur}
        placeholder="Type your message..."
        resizeable="manual"
        attributes={{
          TextAreaElement: {
            'aria-label': `Message ${position}`,
            ...{ 'data-testid': 'guardrail-check-message-content' },
          },
        }}
      />
      <KeyValueEditorRemoveButton
        type="button"
        className="mt-1.5"
        aria-label={`Remove row ${position}`}
        disabled={count <= 1}
        onClick={onRemove}
      />
      <KeyValueEditorRowMenu
        className="mt-1.5"
        aria-label={`Actions for row ${position}`}
        items={[
          {
            children: 'Move up',
            disabled: index === 0,
            onSelect: () => onMove({ from: index, to: index - 1 }),
          },
          {
            children: 'Move down',
            disabled: position === count,
            onSelect: () => onMove({ from: index, to: index + 1 }),
          },
          { kind: 'divider' },
          { children: 'Duplicate', onSelect: onDuplicate },
        ]}
      />
    </KeyValueEditorRow>
  );
};
