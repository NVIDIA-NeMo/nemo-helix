// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  eventToStep,
  isSingleKeyShortcut,
  SEQUENCE_TIMEOUT_MS,
  type Shortcut,
} from '@studio/components/CommandPalette/shortcuts';
import { useEffect, useLayoutEffect, useRef, useState } from 'react';

/** The longest sequence a user can record, matching the built-in `g d` style. */
const MAX_STEPS = 2;

/**
 * Captures the next shortcut the user presses. A chord with Ctrl, Alt, or Meta finishes at once;
 * a plain key waits briefly for an optional second key. Escape cancels. While recording, keys are
 * swallowed so they neither trigger shortcuts nor close the dialog.
 */
export const useShortcutRecorder = (onRecorded: (id: string, shortcut: Shortcut) => void) => {
  const [recordingId, setRecordingId] = useState<string | null>(null);
  const [steps, setSteps] = useState<string[]>([]);
  const onRecordedRef = useRef(onRecorded);
  useLayoutEffect(() => {
    onRecordedRef.current = onRecorded;
  });

  useEffect(() => {
    if (!recordingId) return;
    let captured: string[] = [];
    let timer: ReturnType<typeof setTimeout> | undefined;

    const finish = () => {
      clearTimeout(timer);
      if (captured.length > 0) onRecordedRef.current(recordingId, captured);
      setRecordingId(null);
      setSteps([]);
    };

    const onKeyDown = (event: KeyboardEvent) => {
      // Capture phase plus stopPropagation: nothing else in the page sees the keys being recorded.
      event.preventDefault();
      event.stopPropagation();
      if (event.repeat || event.isComposing) return;
      if (event.key === 'Escape') {
        clearTimeout(timer);
        setRecordingId(null);
        setSteps([]);
        return;
      }
      const step = eventToStep(event);
      if (!step) return;
      captured = [...captured, step];
      setSteps(captured);
      clearTimeout(timer);
      if (captured.length >= MAX_STEPS || !isSingleKeyShortcut([step])) {
        finish();
      } else {
        timer = setTimeout(finish, SEQUENCE_TIMEOUT_MS);
      }
    };

    window.addEventListener('keydown', onKeyDown, true);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      clearTimeout(timer);
    };
  }, [recordingId]);

  return {
    recordingId,
    /** Keys pressed so far in the current recording. */
    steps,
    start: (id: string) => {
      setSteps([]);
      setRecordingId(id);
    },
    cancel: () => {
      setSteps([]);
      setRecordingId(null);
    },
  };
};
