// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { EditDiff } from '@nemo/common/src/components/AssistantChat/work/EditDiff';
import { MockToastProvider } from '@nemo/common/src/tests/MockToastProvider';
import { render, screen, waitFor, within } from '@testing-library/react';
import type { ComponentProps } from 'react';

const renderDiff = (props: ComponentProps<typeof EditDiff>) =>
  render(
    <MockToastProvider>
      <EditDiff {...props} />
    </MockToastProvider>
  );

/** Waits for the highlighter, so it does not update the diff after the test has finished. */
const renderSettledDiff = async (props: ComponentProps<typeof EditDiff>) => {
  renderDiff(props);
  await waitFor(() => {
    expect(screen.getByTestId('assistant-work-edit-diff')).not.toHaveAttribute(
      'data-highlight',
      'loading'
    );
  });
};

const getPanel = (side: 'after' | 'before') =>
  screen.getByTestId(`assistant-work-edit-diff-${side}`);

const getRows = (side: 'after' | 'before', kind: 'change' | 'context' | 'filler' | 'gap') =>
  within(getPanel(side))
    .queryAllByTestId('assistant-work-edit-diff-row')
    .filter((row) => row.getAttribute('data-kind') === kind);

describe('EditDiff', () => {
  it('tints removed lines on the left and added lines on the right', async () => {
    await renderSettledDiff({ after: 'let a = 2;', before: 'let a = 1;', path: 'src/a.ts' });

    const [removed] = getRows('before', 'change');
    const [added] = getRows('after', 'change');
    expect(removed).toHaveClass('bg-feedback-danger/25');
    expect(removed).toHaveTextContent('−let a = 1;');
    expect(added).toHaveClass('bg-feedback-success/25');
    expect(added).toHaveTextContent('+let a = 2;');
    expect(within(removed).getByText('−')).toHaveClass('text-feedback-danger');
    expect(within(added).getByText('+')).toHaveClass('text-feedback-success');
  });

  it('shows unchanged lines in both panels without a tint', async () => {
    await renderSettledDiff({ after: 'a\nB\nc', before: 'a\nb\nc', path: 'notes.txt' });

    for (const side of ['before', 'after'] as const) {
      const context = getRows(side, 'context');
      expect(context).toHaveLength(2);
      for (const row of context) {
        expect(row).not.toHaveClass('bg-feedback-danger/25');
        expect(row).not.toHaveClass('bg-feedback-success/25');
      }
    }
  });

  it('pads the shorter side with filler rows so the panels line up', async () => {
    await renderSettledDiff({ after: 'x1\nx2\nx3', before: 'x', path: 'notes.txt' });

    expect(getRows('before', 'change')).toHaveLength(1);
    expect(getRows('before', 'filler')).toHaveLength(2);
    expect(getRows('after', 'change')).toHaveLength(3);
    expect(getRows('after', 'filler')).toHaveLength(0);
  });

  it('shows a deleted trailing blank line', async () => {
    await renderSettledDiff({ after: 'a\n', before: 'a\n\n', path: 'notes.txt' });

    expect(getRows('before', 'context')).toHaveLength(1);
    expect(getRows('before', 'change')).toHaveLength(1);
    expect(getRows('after', 'context')).toHaveLength(1);
    expect(getRows('after', 'filler')).toHaveLength(1);
  });

  it('folds unchanged lines far from the change into a gap row in both panels', async () => {
    const lines = Array.from({ length: 20 }, (_, index) => `line ${index}`);
    const changed = [...lines];
    changed[10] = 'line ten';

    await renderSettledDiff({
      after: changed.join('\n'),
      before: lines.join('\n'),
      path: 'notes.txt',
    });

    for (const side of ['before', 'after'] as const) {
      expect(getRows(side, 'gap').map((gap) => gap.textContent)).toEqual([
        '7 unchanged lines',
        '6 unchanged lines',
      ]);
    }
    expect(getPanel('before')).not.toHaveTextContent('line 0');
  });

  it('shows only the added side for an edit that only adds', async () => {
    await renderSettledDiff({ after: 'const added = true;', path: 'src/a.ts' });

    expect(screen.queryByTestId('assistant-work-edit-diff-before')).not.toBeInTheDocument();
    expect(within(getPanel('after')).getByText('src/a.ts · after')).toBeInTheDocument();
    expect(screen.getByLabelText('Copy after')).toBeInTheDocument();
    expect(screen.queryByLabelText('Copy before')).not.toBeInTheDocument();
  });

  it('shows only the removed side for an edit that only deletes', async () => {
    await renderSettledDiff({ before: 'const gone = true;', path: 'src/a.ts' });

    expect(screen.queryByTestId('assistant-work-edit-diff-after')).not.toBeInTheDocument();
    expect(within(getPanel('before')).getByText('src/a.ts · before')).toBeInTheDocument();
  });

  it('labels each panel with the path and the edit number', async () => {
    await renderSettledDiff({ after: 'b', before: 'a', path: 'src/vars.ts', suffix: ' (2/3)' });

    expect(screen.getByText('src/vars.ts · before (2/3)')).toBeInTheDocument();
    expect(screen.getByText('src/vars.ts · after (2/3)')).toBeInTheDocument();
  });

  it('stacks the panels below the container width and splits them above it', async () => {
    await renderSettledDiff({ after: 'b', before: 'a', path: 'notes.txt' });

    expect(screen.getByTestId('assistant-work-edit-diff-grid')).toHaveClass(
      'grid-cols-1',
      '@xl:grid-cols-2'
    );
  });

  it('adds syntax colours to the lines once the highlighter has loaded', async () => {
    renderDiff({ after: 'const a = 2;', before: 'const a = 1;', path: 'src/a.ts' });

    const diff = screen.getByTestId('assistant-work-edit-diff');
    expect(diff).toHaveAttribute('data-highlight', 'loading');
    await waitFor(() => {
      expect(diff).toHaveAttribute('data-highlight', 'ready');
    });

    const [removed] = getRows('before', 'change');
    expect(within(removed).getByText('const')).toHaveAttribute('style');
    expect(removed).toHaveTextContent('−const a = 1;');
  });

  it('keeps plain text for a file type it cannot highlight', async () => {
    await renderSettledDiff({ after: 'b', before: 'a', path: 'data.unknownext' });

    expect(screen.getByTestId('assistant-work-edit-diff')).toHaveAttribute(
      'data-highlight',
      'plain'
    );
    expect(getPanel('after')).toHaveTextContent('+b');
  });
});
