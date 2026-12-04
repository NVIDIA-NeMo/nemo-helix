// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { PAGE_SEARCH_INPUT_SELECTOR } from '@nemo/common/src/constants/pageSearch';
import { isCommandPaletteChord, shouldIgnoreSingleKeyShortcut } from '@studio/util/keyboard';
import { useEffect, useRef } from 'react';

/** First key of a go-to sequence: `g` then `j` opens Jobs. */
export const GO_TO_PREFIX_KEY = 'g';

/** How long after `g` the second key still counts as part of the sequence. */
export const GO_TO_SEQUENCE_TIMEOUT_MS = 1500;

export interface GlobalShortcutOptions {
  /** Off while the workspace is loading or the palette is turned off. */
  enabled: boolean;
  /** ⌘K / Ctrl+K. Fires from text fields too: a modifier chord can't be typed text. */
  onTogglePalette: () => void;
  /** `?`. */
  onShowShortcuts?: () => void;
  /** Second key of a `g` sequence, lowercase, to the page it opens. */
  goToTargets?: ReadonlyMap<string, string>;
  onGoTo?: (href: string) => void;
}

/**
 * Studio's global keyboard shortcuts, attached to `window` while `enabled`.
 *
 * The palette chord listens in the capture phase so a focused widget can't swallow it. The
 * single-key shortcuts (`/`, `?`, `g` then a letter) listen in the bubble phase and stand down
 * whenever the user is typing, a widget that uses printable keys has focus, a dialog is open, or
 * an earlier handler already called `preventDefault`.
 */
export const useGlobalShortcuts = (options: GlobalShortcutOptions): void => {
  // Read through a ref so new handler identities don't re-attach the listeners.
  const optionsRef = useRef(options);
  useEffect(() => {
    optionsRef.current = options;
  });

  const { enabled } = options;

  useEffect(() => {
    if (!enabled) return undefined;

    let goToStartedAt: number | null = null;

    const onKeyDownCapture = (event: KeyboardEvent) => {
      if (event.isComposing || !isCommandPaletteChord(event)) return;
      event.preventDefault();
      event.stopPropagation();
      goToStartedAt = null;
      optionsRef.current.onTogglePalette();
    };

    const onKeyDown = (event: KeyboardEvent) => {
      if (shouldIgnoreSingleKeyShortcut(event)) {
        goToStartedAt = null;
        return;
      }
      const { onShowShortcuts, goToTargets, onGoTo } = optionsRef.current;
      const now = Date.now();

      if (goToStartedAt !== null && now - goToStartedAt <= GO_TO_SEQUENCE_TIMEOUT_MS) {
        goToStartedAt = null;
        const href = goToTargets?.get(event.key.toLowerCase());
        if (href && onGoTo) {
          event.preventDefault();
          onGoTo(href);
        }
        return;
      }
      goToStartedAt = null;

      if (event.key === GO_TO_PREFIX_KEY && goToTargets && goToTargets.size > 0) {
        goToStartedAt = now;
        return;
      }
      if (event.key === '/') {
        const search = document.querySelector<HTMLInputElement>(PAGE_SEARCH_INPUT_SELECTOR);
        if (search) {
          event.preventDefault();
          search.focus();
        }
        return;
      }
      if (event.key === '?' && onShowShortcuts) {
        event.preventDefault();
        onShowShortcuts();
      }
    };

    window.addEventListener('keydown', onKeyDownCapture, true);
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('keydown', onKeyDownCapture, true);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [enabled]);
};
