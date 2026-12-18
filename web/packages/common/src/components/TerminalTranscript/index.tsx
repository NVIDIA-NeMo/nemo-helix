// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CopyButton } from '@nemo/common/src/components/CopyButton';
import { CopyGeneric } from '@nemo/icons/icons';
import { TerminalLine, type TerminalLineProps } from '@nvidia/foundations-react-core';
import cn from 'classnames';

export type TerminalLineKind = NonNullable<TerminalLineProps['kind']>;

export interface TerminalTranscriptLine {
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
): readonly TerminalTranscriptLine[] => {
  const lines = text.split(/\r?\n/);
  while (lines.length > 0 && lines[lines.length - 1].trim() === '') {
    lines.pop();
  }
  return lines.map((line) => ({ kind, text: line }));
};

interface TerminalTranscriptProps {
  /** Accessible name of the log that holds the lines. */
  readonly 'aria-label': string;
  /** Tailwind max-height class of the scroll area. */
  readonly maxHeightClassName?: string;
  /** Text the copy button copies. No copy button renders without it. */
  readonly copyText?: string;
  readonly copyLabel?: string;
  readonly lines: readonly TerminalTranscriptLine[];
}

/**
 * A scrollable transcript of terminal lines, such as a command and its output.
 * It is a `log` region, because lines arrive over time as the command runs.
 */
export const TerminalTranscript = ({
  'aria-label': ariaLabel,
  copyLabel = 'Copy',
  copyText,
  lines,
  maxHeightClassName = 'max-h-72',
}: TerminalTranscriptProps) => (
  <div className="relative min-w-0 rounded-md border border-base bg-surface-sunken">
    {/* Focusable so keyboard users can scroll long output. */}
    <div
      aria-label={ariaLabel}
      className={cn(
        'overflow-auto px-density-md py-density-sm',
        maxHeightClassName,
        copyText ? 'pr-10' : undefined
      )}
      role="log"
      tabIndex={0}
    >
      {lines.map((line, index) => (
        <TerminalLine key={index} kind={line.kind}>
          {line.text}
        </TerminalLine>
      ))}
    </div>
    {copyText ? (
      <CopyButton
        aria-label={copyLabel}
        className="absolute right-density-xs top-density-xs"
        color="neutral"
        kind="tertiary"
        size="tiny"
        text={copyText}
      >
        <CopyGeneric size="12" />
      </CopyButton>
    ) : null}
  </div>
);
