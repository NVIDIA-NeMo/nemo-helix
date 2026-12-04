// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KeyboardShortcutsModal } from '@studio/components/KeyboardShortcuts/KeyboardShortcutsModal';
import { render, screen, within } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';

const renderModal = (goToTargets: ReadonlyMap<string, string> = new Map([['j', '/w/jobs']])) => {
  const onClose = vi.fn();
  render(<KeyboardShortcutsModal open onClose={onClose} goToTargets={goToTargets} />);
  return { onClose, dialog: screen.getByRole('dialog', { name: 'Keyboard Shortcuts' }) };
};

describe('KeyboardShortcutsModal', () => {
  it('lists the general and palette shortcuts', () => {
    const { dialog } = renderModal();

    for (const text of [
      'Open command palette',
      'Focus search on this page',
      'Show keyboard shortcuts',
      'Move between results',
    ]) {
      expect(within(dialog).getByText(text)).toBeInTheDocument();
    }
  });

  it('lists only the go-to shortcuts this workspace can use', () => {
    const { dialog } = renderModal();

    expect(within(dialog).getByText('Go to Jobs')).toBeInTheDocument();
    expect(within(dialog).queryByText('Go to Agents')).not.toBeInTheDocument();
  });

  it('drops the Go To section when no go-to page is available', () => {
    const { dialog } = renderModal(new Map());

    expect(within(dialog).queryByRole('region', { name: 'Go To' })).not.toBeInTheDocument();
  });

  it('closes from the Close button', async () => {
    const user = userEvent.setup();
    const { dialog, onClose } = renderModal();

    await user.click(within(dialog).getByRole('button', { name: 'Close' }));

    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
