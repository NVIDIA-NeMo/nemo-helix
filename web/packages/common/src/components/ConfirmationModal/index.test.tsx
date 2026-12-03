// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  ConfirmationModal,
  type ConfirmationModalProps,
} from '@nemo/common/src/components/ConfirmationModal';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const renderModal = (props: Partial<ConfirmationModalProps> = {}) => {
  const onClose = vi.fn();
  const onNotify = vi.fn();
  const onConfirm = vi.fn().mockResolvedValue(true);
  render(
    <ConfirmationModal
      open
      onClose={onClose}
      onConfirm={onConfirm}
      onNotify={onNotify}
      title="Run it?"
      description="Runs the thing."
      submitButtonText="Run"
      successText="Ran."
      errorText="Couldn't run."
      {...props}
    />
  );
  return { onClose, onNotify, onConfirm, user: userEvent.setup() };
};

const submitButton = () => screen.getByRole('button', { name: 'Run' });

describe('ConfirmationModal', () => {
  it('blocks a second submit while pending and stays open', async () => {
    const onConfirm = vi.fn(() => new Promise<boolean>(() => {}));
    const { onClose, user } = renderModal({ onConfirm });

    const submit = submitButton();
    await user.click(submit);
    await waitFor(() => expect(submit).toBeDisabled());
    await user.click(submit);

    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
  });

  it('closes after the confirm succeeds and shows the success toast', async () => {
    const { onClose, onNotify, user } = renderModal();

    await user.click(submitButton());

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(onNotify).toHaveBeenCalledWith('Ran.', 'success', undefined);
  });

  describe('with closeOnConfirm', () => {
    it('closes before the confirm settles', async () => {
      const onConfirm = vi.fn(() => new Promise<boolean>(() => {}));
      const { onClose, onNotify, user } = renderModal({ onConfirm, closeOnConfirm: true });

      await user.click(submitButton());

      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
      expect(onNotify).not.toHaveBeenCalled();
    });

    it('confirms once when submitted twice while the caller keeps it open', async () => {
      const onConfirm = vi.fn(() => new Promise<boolean>(() => {}));
      const { onClose, user } = renderModal({ onConfirm, closeOnConfirm: true });

      await user.click(submitButton());
      await user.click(submitButton());

      expect(onConfirm).toHaveBeenCalledTimes(1);
      expect(onClose).toHaveBeenCalledTimes(1);
    });
  });
});
