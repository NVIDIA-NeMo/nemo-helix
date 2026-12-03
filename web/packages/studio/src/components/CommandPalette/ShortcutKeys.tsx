// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Kbd } from '@nvidia/foundations-react-core';
import { stepLabels, type Shortcut } from '@studio/components/CommandPalette/shortcuts';
import type { FC } from 'react';

interface Props {
  shortcut: Shortcut;
  isMac: boolean;
}

/** Keycaps for a shortcut: one cap per key for a chord, one cap per step for a sequence. */
export const ShortcutKeys: FC<Props> = ({ shortcut, isMac }) => {
  if (shortcut.length === 1) {
    return <Kbd size="small" items={stepLabels(shortcut[0], isMac)} />;
  }
  return (
    <Kbd
      size="small"
      items={shortcut.map((step) => stepLabels(step, isMac).join(''))}
      slotSeparator="then"
    />
  );
};
