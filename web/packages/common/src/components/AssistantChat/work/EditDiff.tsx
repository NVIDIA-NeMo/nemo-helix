// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type DiffLine,
  type DiffRow,
  getDiffRows,
  splitDiffLines,
} from '@nemo/common/src/components/AssistantChat/work/diffRows';
import { CopyButton } from '@nemo/common/src/components/CopyButton';
import { getLanguageFromFilePath } from '@nemo/common/src/utils/codeSnippet';
import { CopyGeneric } from '@nemo/icons/icons';
import {
  type CodeSnippetLanguage,
  highlightCode,
  sanitizeCodeHtml,
  Text,
} from '@nvidia/foundations-react-core';
import cn from 'classnames';
import { useEffect, useMemo, useState } from 'react';

type DiffSide = 'after' | 'before';

interface EditDiffProps {
  /** The replacement text; omitted for an edit that only deletes. */
  readonly after?: string;
  /** The replaced text; omitted for an edit that only adds. */
  readonly before?: string;
  readonly path: string;
  /** Tells apart the edits of one `MultiEdit`, such as " (2/3)". */
  readonly suffix?: string;
}

/** `plain` text has no highlighting to wait for; `loading` becomes `ready` or, on failure, `plain`. */
type HighlightStatus = 'loading' | 'plain' | 'ready';

interface Highlight {
  readonly lines?: readonly string[];
  readonly status: HighlightStatus;
}

interface SettledHighlight extends Highlight {
  readonly key: string;
}

const PLAIN_HIGHLIGHT: Highlight = { status: 'plain' };
const LOADING_HIGHLIGHT: Highlight = { status: 'loading' };

const SIDE_MARKERS: Record<DiffSide, string> = { after: '+', before: '−' };

// Tinted with the feedback colours so the rows follow the theme; the tint sits behind the
// syntax colours, which keep the line readable.
const SIDE_TINTS: Record<DiffSide, string> = {
  // The dark theme's success background is near black, so tint from its brighter text colour.
  after: 'bg-feedback-success/15 dark:bg-(color:--text-color-feedback-success)/15',
  before: 'bg-feedback-danger/15 dark:bg-feedback-danger/30',
};

const SIDE_MARKER_COLORS: Record<DiffSide, string> = {
  after: 'text-feedback-success',
  before: 'text-feedback-danger',
};

const parseHighlightedLines = (html: string): readonly string[] => {
  const document = new DOMParser().parseFromString(html, 'text/html');
  return Array.from(document.querySelectorAll('code > .line'), (line) =>
    sanitizeCodeHtml(line.innerHTML)
  );
};

/**
 * The syntax-highlighted HTML of each line of `text`, once the highlighter has loaded. Until then,
 * and if highlighting fails, the rows show the text unhighlighted.
 */
const useHighlight = (text: string, language: CodeSnippetLanguage): Highlight => {
  const [settled, setSettled] = useState<SettledHighlight>();
  const highlightable = language !== 'text' && text !== '';
  const key = `${language}\u0000${text}`;

  useEffect(() => {
    if (!highlightable) {
      return undefined;
    }
    let cancelled = false;
    highlightCode(text, language)
      .then((html) => {
        if (!cancelled) {
          setSettled({ key, lines: parseHighlightedLines(html), status: 'ready' });
        }
      })
      .catch(() => {
        if (!cancelled) {
          setSettled({ key, status: 'plain' });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [highlightable, key, language, text]);

  if (!highlightable) {
    return PLAIN_HIGHLIGHT;
  }
  return settled?.key === key ? settled : LOADING_HIGHLIGHT;
};

/** Loading while either shown side is, ready once a shown side is highlighted, else plain. */
const combineHighlights = (highlights: readonly Highlight[]): HighlightStatus => {
  if (highlights.some(({ status }) => status === 'loading')) {
    return 'loading';
  }
  return highlights.some(({ status }) => status === 'ready') ? 'ready' : 'plain';
};

const DiffCell = ({
  highlightedLines,
  line,
}: {
  readonly highlightedLines?: readonly string[];
  readonly line: DiffLine;
}) => {
  const html = highlightedLines?.[line.index];
  return (
    <span className="whitespace-pre pr-density-md">
      {html === undefined ? (
        line.text || ' '
      ) : (
        // `html` is one line of Shiki output from KUI's `highlightCode`, sanitized above.
        <span dangerouslySetInnerHTML={{ __html: html || ' ' }} />
      )}
    </span>
  );
};

const DiffRowView = ({
  highlightedLines,
  row,
  side,
}: {
  readonly highlightedLines?: readonly string[];
  readonly row: DiffRow;
  readonly side: DiffSide;
}) => {
  if (row.kind === 'gap') {
    return (
      <div
        className="select-none px-density-md text-subtle"
        data-kind="gap"
        data-testid="assistant-work-edit-diff-row"
      >
        {row.count} unchanged {row.count === 1 ? 'line' : 'lines'}
      </div>
    );
  }

  const line = row[side];
  if (!line) {
    // The other side has a line here, so keep this one's height to line the panels up. Stacked
    // panels have nothing to line up with.
    return (
      <div
        aria-hidden
        className="hidden @xl:block"
        data-kind="filler"
        data-testid="assistant-work-edit-diff-row"
      >
        &nbsp;
      </div>
    );
  }

  const changed = row.kind === 'change';
  return (
    <div
      className={cn('flex', changed && SIDE_TINTS[side])}
      data-kind={row.kind}
      data-testid="assistant-work-edit-diff-row"
    >
      <span
        className={cn(
          'w-density-lg shrink-0 select-none text-center',
          changed ? SIDE_MARKER_COLORS[side] : 'text-subtle'
        )}
      >
        {changed ? SIDE_MARKERS[side] : ' '}
      </span>
      <DiffCell highlightedLines={highlightedLines} line={line} />
    </div>
  );
};

const DiffPanel = ({
  highlightedLines,
  label,
  rows,
  side,
  text,
}: {
  readonly highlightedLines?: readonly string[];
  readonly label: string;
  readonly rows: readonly DiffRow[];
  readonly side: DiffSide;
  readonly text: string;
}) => (
  <div
    className="min-w-0 overflow-hidden rounded-md border border-base bg-surface-sunken"
    data-testid={`assistant-work-edit-diff-${side}`}
  >
    <div className="flex items-center gap-density-xs border-b border-base px-density-md py-density-xs">
      <Text kind="mono/sm" className="mr-auto truncate" title={label}>
        {label}
      </Text>
      <CopyButton
        aria-label={`Copy ${side}`}
        color="neutral"
        kind="tertiary"
        size="tiny"
        text={text}
      >
        <CopyGeneric size="12" />
      </CopyButton>
    </div>
    <div className="max-h-[22rem] overflow-auto">
      <Text asChild kind="mono/sm">
        <div className="w-max min-w-full py-density-xs">
          {rows.map((row, index) => (
            // Rows have no id and never reorder, so the index is a stable key.
            <DiffRowView key={index} highlightedLines={highlightedLines} row={row} side={side} />
          ))}
        </div>
      </Text>
    </div>
  </div>
);

/**
 * What an edit replaced and what it put there, as a side-by-side diff: removed lines tinted red on
 * the left, added lines tinted green on the right, with a few unchanged lines around each change.
 * Below the container's `@xl` width the panels stack, the removed text above the added text. A side
 * with no text (an edit that only adds or only deletes) shows no panel.
 */
export const EditDiff = ({ after, before, path, suffix = '' }: EditDiffProps) => {
  const language = getLanguageFromFilePath(path) ?? 'text';
  const beforeText = useMemo(() => splitDiffLines(before ?? '').join('\n'), [before]);
  const afterText = useMemo(() => splitDiffLines(after ?? '').join('\n'), [after]);
  // `getDiffRows` splits the text itself; diffing the already-split text would drop a second
  // trailing newline and hide a deleted blank line.
  const rows = useMemo(() => getDiffRows(before ?? '', after ?? ''), [after, before]);
  const beforeHighlight = useHighlight(beforeText, language);
  const afterHighlight = useHighlight(afterText, language);
  const showBefore = Boolean(before);
  const showAfter = Boolean(after);
  const highlightStatus = combineHighlights([
    ...(showBefore ? [beforeHighlight] : []),
    ...(showAfter ? [afterHighlight] : []),
  ]);

  return (
    <div
      className="@container min-w-0"
      data-highlight={highlightStatus}
      data-testid="assistant-work-edit-diff"
    >
      <div
        className={cn(
          'grid grid-cols-1 gap-density-md',
          showBefore && showAfter && '@xl:grid-cols-2'
        )}
        data-testid="assistant-work-edit-diff-grid"
      >
        {showBefore ? (
          <DiffPanel
            highlightedLines={beforeHighlight.lines}
            label={`${path} · before${suffix}`}
            rows={rows}
            side="before"
            text={before ?? ''}
          />
        ) : null}
        {showAfter ? (
          <DiffPanel
            highlightedLines={afterHighlight.lines}
            label={`${path} · after${suffix}`}
            rows={rows}
            side="after"
            text={after ?? ''}
          />
        ) : null}
      </div>
    </div>
  );
};
