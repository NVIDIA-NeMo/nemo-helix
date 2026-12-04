// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  CancelConfirmationModal,
  type CancelConfirmationModalProps,
} from '@nemo/common/src/components/CancelConfirmationModal';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent, { type UserEvent } from '@testing-library/user-event';
import { AxiosError, AxiosHeaders } from 'axios';

const DESCRIPTION = "Cancelling stops this job and can't be undone.";

const renderModal = (props: Partial<CancelConfirmationModalProps> = {}) => {
  const onClose = vi.fn();
  const onNotify = vi.fn();
  const onCancel = vi.fn().mockResolvedValue(undefined);
  render(
    <CancelConfirmationModal
      open
      onClose={onClose}
      onCancel={onCancel}
      onNotify={onNotify}
      entity="job"
      id="sft-run-1"
      description={DESCRIPTION}
      {...props}
    />
  );
  return { onClose, onNotify, onCancel, user: userEvent.setup() };
};

const submitButton = () => screen.getByRole('button', { name: 'Cancel Job' });
const dismissButton = () => screen.getByRole('button', { name: 'Cancel' });

describe('CancelConfirmationModal', () => {
  it('names the entity and job in the heading and button', async () => {
    renderModal();

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText("Cancel job 'sft-run-1'?")).toBeInTheDocument();
    expect(within(dialog).getByText(DESCRIPTION)).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Cancel Job' })).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeInTheDocument();
    expect(within(dialog).queryByRole('textbox')).not.toBeInTheDocument();
  });

  it('capitalizes a multi-word entity in the button', async () => {
    renderModal({ entity: 'Data Designer job' });

    expect(await screen.findByText("Cancel Data Designer job 'sft-run-1'?")).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Cancel Data Designer Job' })).toBeInTheDocument();
  });

  it('marks the dismiss button as initially focused', async () => {
    renderModal();

    expect(await screen.findByRole('button', { name: 'Cancel' })).toHaveAttribute('autofocus');
    expect(submitButton()).not.toHaveAttribute('autofocus');
  });

  it.each([
    ['the dismiss button', (user: UserEvent) => user.click(dismissButton())],
    [
      'Escape',
      (user: UserEvent) => {
        dismissButton().focus();
        return user.keyboard('{Escape}');
      },
    ],
  ])('closes via %s without cancelling', async (_, dismiss) => {
    const { onCancel, onClose, user } = renderModal();
    await screen.findByRole('dialog');

    await dismiss(user);

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(onCancel).not.toHaveBeenCalled();
  });

  it('cancels and closes without a success toast', async () => {
    const { onCancel, onClose, onNotify, user } = renderModal();

    await user.click(submitButton());

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onNotify).not.toHaveBeenCalled();
  });

  it('blocks a second submit while pending but keeps the dismiss button enabled', async () => {
    const onCancel = vi.fn(() => new Promise<void>(() => {}));
    const { onClose, user } = renderModal({ onCancel });

    const submit = submitButton();
    await user.click(submit);
    await waitFor(() => expect(submit).toBeDisabled());
    await user.click(submit);

    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(dismissButton()).toBeEnabled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('shows the API detail as an error toast when the cancel is rejected', async () => {
    const error = new AxiosError('Request failed with status code 409', '409', undefined, null, {
      status: 409,
      statusText: 'Conflict',
      headers: {},
      config: { headers: new AxiosHeaders() },
      data: { detail: 'Job already finished.' },
    });
    const { onClose, onNotify, user } = renderModal({
      onCancel: vi.fn().mockRejectedValue(error),
    });

    await user.click(submitButton());

    await waitFor(() =>
      expect(onNotify).toHaveBeenCalledWith('Job already finished.', 'error', undefined)
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('shows the generated error toast when the cancel rejects without an Error', async () => {
    const { onNotify, user } = renderModal({
      onCancel: vi.fn().mockRejectedValue(undefined),
    });

    await user.click(submitButton());

    await waitFor(() =>
      expect(onNotify).toHaveBeenCalledWith("Couldn't cancel job 'sft-run-1'.", 'error', undefined)
    );
  });
});
