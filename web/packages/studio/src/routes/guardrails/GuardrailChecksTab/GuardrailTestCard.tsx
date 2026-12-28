// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { Add } from '@nemo/icons/icons';
import {
  Flex,
  KeyValueEditor,
  KeyValueEditorAddButton,
  type KeyValueEditorMove,
  Panel,
  SegmentedControl,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import { useUpdateGuardrailCheck } from '@studio/api/guardrail-checks/hooks';
import type {
  GuardrailCheckEntity,
  GuardrailCheckMessage,
} from '@studio/api/guardrail-checks/types';
import {
  type GuardrailCheckFormValues,
  type GuardrailMessageFormRow,
  GuardrailMessageRow,
} from '@studio/routes/guardrails/GuardrailChecksTab/GuardrailMessageRow';
import { type FC, type FocusEvent, useCallback, useEffect, useRef, useState } from 'react';
import { useFieldArray, useForm, useWatch } from 'react-hook-form';

interface GuardrailTestCardProps {
  check: GuardrailCheckEntity;
  index: number;
  workspace: string;
  /** Registers this card's flusher with the editor; called with `null` on unmount. */
  registerFlush: (name: string, flush: (() => Promise<GuardrailCheckEntity>) | null) => void;
}

type ViewMode = 'chat' | 'json';

let lastRowId = 0;

const createMessageRow = (
  role: GuardrailMessageFormRow['role'] = 'user',
  content = ''
): GuardrailMessageFormRow => {
  lastRowId += 1;
  return { rowId: lastRowId, role, content };
};

/** Whether the user has typed since a save was dispatched. */
const isSameRows = (a: GuardrailMessageFormRow[], b: GuardrailMessageFormRow[]): boolean =>
  a.length === b.length &&
  a.every((row, i) => row.role === b[i]?.role && row.content === b[i]?.content);

/** Server messages -> RHF rows. Non-string content is coerced to '' (the editor is text-only). */
const toFormRows = (messages: GuardrailCheckMessage[]): GuardrailMessageFormRow[] => {
  const rows = messages.map((m) =>
    createMessageRow(m.role, typeof m.content === 'string' ? m.content : '')
  );
  return rows.length > 0 ? rows : [createMessageRow()];
};

/** RHF rows -> server messages. */
const toCheckMessages = (rows: GuardrailMessageFormRow[]): GuardrailCheckMessage[] =>
  rows.map(({ role, content }) => ({ role, content }) as GuardrailCheckMessage);

export const GuardrailTestCard: FC<GuardrailTestCardProps> = ({
  check,
  index,
  workspace,
  registerFlush,
}) => {
  const toast = useToast();
  const [viewMode, setViewMode] = useState<ViewMode>('chat');

  const form = useForm<GuardrailCheckFormValues>({
    defaultValues: { messages: toFormRows(check.data.messages) },
  });
  // Read during render so RHF's formState proxy subscribes to dirty transitions.
  const { isDirty } = form.formState;
  const { fields, append, insert, move, remove } = useFieldArray({
    control: form.control,
    name: 'messages',
  });

  // Sync the RHF draft if the server entity is refreshed externally.
  const lastCheckId = useRef(check.id);
  useEffect(() => {
    if (check.id !== lastCheckId.current) {
      lastCheckId.current = check.id;
      form.reset({ messages: toFormRows(check.data.messages) });
    }
  }, [check.id, check.data.messages, form]);

  const latestCheckRef = useRef(check);
  useEffect(() => {
    const latest = latestCheckRef.current;
    if (check.id !== latest.id || check.db_version > latest.db_version) {
      latestCheckRef.current = check;
    }
  }, [check]);

  const { mutateAsync: updateCheck } = useUpdateGuardrailCheck({
    onError: (error) => {
      toast.error(getErrorMessage(error, 'Failed to save check'));
    },
  });

  // "Run Tests" awaits this so a run never executes against an already-edited-past snapshot.
  const pendingSaveRef = useRef<Promise<GuardrailCheckEntity> | null>(null);

  const persist = useCallback((): Promise<GuardrailCheckEntity> => {
    const rows = form.getValues('messages').map((row) => ({ ...row }));

    const save = async (): Promise<GuardrailCheckEntity> => {
      const base = latestCheckRef.current;
      try {
        const entity = await updateCheck({
          workspace,
          name: base.name,
          patch: {
            data: { ...base.data, messages: toCheckMessages(rows) },
            expected_db_version: base.db_version,
            parent: base.parent,
          },
        });
        latestCheckRef.current = entity;
        // Clear dirty only if nothing was typed since dispatch.
        const current = form.getValues('messages');
        if (isSameRows(current, rows)) {
          form.reset({ messages: current });
        }
        return entity;
      } catch {
        // onError already toasts; don't abort the run. Stays dirty, so the next flush retries.
        return base;
      }
    };

    const saved = (pendingSaveRef.current ?? Promise.resolve()).then(save).finally(() => {
      if (pendingSaveRef.current === saved) {
        pendingSaveRef.current = null;
      }
    });
    pendingSaveRef.current = saved;
    return saved;
  }, [form, updateCheck, workspace]);

  /** What a run executes against: the in-flight save, a fresh save if dirty, else the latest. */
  const flush = useCallback((): Promise<GuardrailCheckEntity> => {
    if (pendingSaveRef.current) {
      return pendingSaveRef.current;
    }
    if (!isDirty) {
      return Promise.resolve(latestCheckRef.current);
    }
    return persist();
  }, [isDirty, persist]);

  useEffect(() => {
    registerFlush(check.name, flush);
    return () => registerFlush(check.name, null);
  }, [check.name, flush, registerFlush]);

  const editorRef = useRef<HTMLDivElement>(null);
  const focusMessage = (i: number) => {
    requestAnimationFrame(() => {
      editorRef.current
        ?.querySelector<HTMLTextAreaElement>(`textarea[name="messages.${i}.content"]`)
        ?.focus();
    });
  };

  const handleMove = ({ from, to }: KeyValueEditorMove) => {
    move(from, to);
    void persist();
  };

  const handleDuplicate = (i: number) => {
    const { role, content } = form.getValues(`messages.${i}`);
    insert(i + 1, createMessageRow(role, content), { shouldFocus: false });
    focusMessage(i + 1);
    void persist();
  };

  const handleRemove = (i: number) => {
    remove(i);
    void persist();
  };

  const handleAddMessage = () => {
    append(createMessageRow(), { shouldFocus: false });
    focusMessage(fields.length);
    void persist();
  };

  // Persist content edits only when focus leaves the message list entirely; moves/duplicates/
  // removes persist explicitly. Skip clean cards — every write bumps db_version.
  const handleContainerBlur = (event: FocusEvent<HTMLDivElement>) => {
    if (event.currentTarget.contains(event.relatedTarget as Node | null)) {
      return;
    }
    if (!isDirty) {
      return;
    }
    void persist();
  };

  const watchedMessages = useWatch({ control: form.control, name: 'messages' });

  return (
    <Panel elevation="high">
      <Stack gap="density-md">
        {/* Card header */}
        <Flex align="center" justify="between">
          <Text kind="label/bold/md">Test {index + 1}</Text>
          <SegmentedControl
            size="small"
            value={viewMode}
            onValueChange={(value) => setViewMode(value as ViewMode)}
            items={[
              { value: 'chat', children: 'Chat' },
              { value: 'json', children: 'JSON' },
            ]}
          />
        </Flex>

        {/* Chat view */}
        {viewMode === 'chat' ? (
          <KeyValueEditor
            ref={editorRef}
            aria-label={`Test ${index + 1} messages`}
            columns={[{ children: 'Role', size: '8rem' }, { children: 'Message' }]}
            onRowMove={handleMove}
            onBlur={handleContainerBlur}
            slotFooter={
              <KeyValueEditorAddButton type="button" onClick={handleAddMessage}>
                <Add aria-hidden />
                Add Message
              </KeyValueEditorAddButton>
            }
          >
            {fields.map((field, i) => (
              <GuardrailMessageRow
                key={field.rowId}
                control={form.control}
                index={i}
                count={fields.length}
                onMove={handleMove}
                onDuplicate={() => handleDuplicate(i)}
                onRemove={() => handleRemove(i)}
              />
            ))}
          </KeyValueEditor>
        ) : (
          /* JSON view (read-only) */
          <pre className="overflow-auto rounded bg-surface p-density-md text-xs font-mono text-text-primary">
            {JSON.stringify(toCheckMessages(watchedMessages ?? []), null, 2)}
          </pre>
        )}
      </Stack>
    </Panel>
  );
};
