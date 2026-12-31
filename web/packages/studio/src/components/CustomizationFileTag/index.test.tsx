// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CustomizationFileTag } from '@studio/components/CustomizationFileTag';
import { CustomizationFileType } from '@studio/constants/customization';
import { render, screen, within } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';

describe('CustomizationFileTag', () => {
  it('shows a single file as one attachment, without a list', async () => {
    const onRemove = vi.fn();
    render(
      <CustomizationFileTag
        fileType={CustomizationFileType.Training}
        files={[{ path: 'training/data.jsonl' }]}
        total={1}
        onRemove={onRemove}
      />
    );

    expect(screen.getByText('training/data.jsonl')).toBeInTheDocument();
    expect(screen.queryByRole('list')).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Remove file training/data.jsonl' }));
    expect(onRemove).toHaveBeenCalledTimes(1);
  });

  it('lists several files and counts the ones not shown', () => {
    render(
      <CustomizationFileTag
        fileType={CustomizationFileType.Validation}
        files={[{ path: 'validation/a.jsonl' }, { path: 'validation/b.jsonl' }]}
        total={5}
        status="success"
      />
    );

    const list = screen.getByRole('list', { name: 'Validation File(s)' });
    expect(within(list).getAllByRole('listitem')).toHaveLength(2);
    expect(screen.getByText('+3 more')).toBeInTheDocument();
  });

  it('shows the no-file text when there are no files', () => {
    render(<CustomizationFileTag fileType={CustomizationFileType.Training} files={[]} total={0} />);

    expect(screen.getByText('No training file(s) detected')).toBeInTheDocument();
  });
});
