// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { TerminalLineProps } from '@nvidia/foundations-react-core';

export type TerminalLineKind = NonNullable<TerminalLineProps['kind']>;

export interface TerminalLineData {
  readonly kind: TerminalLineKind;
  readonly text: string;
}

/**
 * Splits terminal text into one line per row, as TerminalLine renders one line per element.
 * Trailing blank lines, such as the final newline most programs print, are dropped.
 */
export const toTerminalLines = (
  text: string,
  kind: TerminalLineKind
): readonly TerminalLineData[] => {
  const lines = text.split(/\r?\n/);
  while (lines.length > 0 && lines[lines.length - 1].trim() === '') {
    lines.pop();
  }
  return lines.map((line) => ({ kind, text: line }));
};
