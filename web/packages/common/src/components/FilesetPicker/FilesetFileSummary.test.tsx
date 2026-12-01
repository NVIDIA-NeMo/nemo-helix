// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetFileSummary } from '@nemo/common/src/components/FilesetPicker/FilesetFileSummary';
import type { FilesetFileSummarySection } from '@nemo/common/src/components/FilesetPicker/types';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const sections: FilesetFileSummarySection[] = [
  {
    label: 'Training data',
    required: true,
    showSampleCount: true,
    files: [
      { path: 'train/b.jsonl', sampleCount: 1 },
      { path: 'train/a.jsonl', sampleCount: 12_345 },
    ],
  },
  {
    label: 'Validation data',
    required: false,
    showSampleCount: true,
    files: [{ path: 'validation.jsonl' }],
  },
  { label: 'Prompts', required: false, files: [{ path: 'prompts.txt', sampleCount: 3 }] },
];

describe('FilesetFileSummary', () => {
  it('lists each section in order with files sorted by path and their sample counts', () => {
    render(<FilesetFileSummary filesetName="chat" sections={sections} />);

    const training = screen.getByRole('list', { name: 'Training data files in chat' });
    const rows = within(training).getAllByRole('listitem');
    expect(rows.map((row) => row.textContent)).toEqual([
      'train/a.jsonl12,345 samples',
      'train/b.jsonl1 sample',
    ]);
    expect(screen.getByText('Validation data (optional)')).toBeInTheDocument();
    expect(screen.getByText('— samples')).toHaveAttribute('title', 'Unknown sample count');
    expect(screen.queryByText('3 samples')).not.toBeInTheDocument();
  });

  it('flags missing required files and leaves missing optional ones as a heading', () => {
    render(
      <FilesetFileSummary
        filesetName="empty"
        sections={sections.map((section) => ({ ...section, files: [] }))}
      />
    );

    expect(screen.getByText('No training data found')).toBeInTheDocument();
    expect(screen.getByText('Validation data (optional)')).toBeInTheDocument();
    expect(screen.queryByText(/No validation data/)).not.toBeInTheDocument();
    expect(screen.queryByRole('list')).not.toBeInTheDocument();
  });

  it('offers a preview only when the consumer handles it', async () => {
    const onPreviewFile = vi.fn();
    const { rerender } = render(<FilesetFileSummary filesetName="chat" sections={sections} />);
    expect(screen.queryByRole('button', { name: /Preview/ })).not.toBeInTheDocument();

    rerender(
      <FilesetFileSummary filesetName="chat" sections={sections} onPreviewFile={onPreviewFile} />
    );
    await userEvent.click(screen.getByRole('button', { name: 'Preview validation.jsonl' }));

    expect(onPreviewFile).toHaveBeenCalledWith('validation.jsonl');
  });
});
