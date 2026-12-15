// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FileTag } from '@nemo/common/src/components/FileTag';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

describe('FileTag', () => {
  it('shows the file name and details as an attachment', () => {
    const { container } = render(<FileTag fileName="data.jsonl" description="12 kB" />);

    expect(screen.getByText('data.jsonl')).toBeInTheDocument();
    expect(screen.getByText('12 kB')).toBeInTheDocument();
    expect(container.querySelector('.nv-attachment-root')).toBeInTheDocument();
  });

  it('renders a remove button named after the file', async () => {
    const onRemove = vi.fn();
    render(<FileTag fileName="data.jsonl" onRemove={onRemove} />);

    await userEvent.click(screen.getByRole('button', { name: 'Remove file data.jsonl' }));

    expect(onRemove).toHaveBeenCalledTimes(1);
  });

  it('omits the remove button when there is no remove handler', () => {
    render(<FileTag fileName="data.jsonl" />);

    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });

  it('hides the remove and retry buttons when disabled', () => {
    render(
      <FileTag fileName="data.jsonl" status="error" onRemove={vi.fn()} onRetry={vi.fn()} disabled />
    );

    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });

  it('offers retry on error', async () => {
    const onRetry = vi.fn();
    const { container } = render(
      <FileTag
        fileName="data.jsonl"
        status="error"
        description="Upload failed"
        onRetry={onRetry}
        onRemove={vi.fn()}
      />
    );

    expect(container.querySelector('.nv-attachment-root--status-error')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Retry upload data.jsonl' }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it('does not offer retry unless the file has an error', () => {
    render(<FileTag fileName="data.jsonl" status="success" onRetry={vi.fn()} />);

    expect(screen.queryByRole('button', { name: /Retry/ })).not.toBeInTheDocument();
  });

  it('shows no upload status for a pending file', () => {
    const { container } = render(<FileTag fileName="data.jsonl" status="pending" />);

    expect(container.querySelector('[class*="nv-attachment-root--status"]')).toBeNull();
    expect(screen.queryByLabelText('Uploading')).not.toBeInTheDocument();
  });

  it('shows the no-file text, as a button when it can be clicked', async () => {
    const onNoFileClick = vi.fn();
    render(<FileTag noFileText="No training file detected" onNoFileClick={onNoFileClick} />);

    await userEvent.click(screen.getByRole('button', { name: 'No training file detected' }));
    expect(onNoFileClick).toHaveBeenCalledTimes(1);
  });
});
