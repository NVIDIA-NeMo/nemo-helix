// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  CancelConfirmationModal,
  type CancelConfirmationModalProps,
} from '@nemo/common/src/components/CancelConfirmationModal';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent, { type UserEvent } from '@testing-library/user-event';
import { AxiosError, AxiosHeaders } from 'axios';
import { useState } from 'react';

const DESCRIPTION = "Cancelling stops this job and can't be undone.";

const StatefulModal = ({ onClose, ...props }: Omit<CancelConfirmationModalProps, 'open'>) => {
  const [open, setOpen] = useState(true);
  return (
    <CancelConfirmationModal
      {...props}
      open={open}
      onClose={() => {
        onClose();
        setOpen(false);
      }}
    />
  );
};

const renderModal = (props: Partial<CancelConfirmationModalProps> = {}) => {
  const onClose = vi.fn();
  const onNotify = vi.fn();
  const onCancel = vi.fn().mockResolvedValue(undefined);
  const modal = (extra: Partial<CancelConfirmationModalProps> = {}) => (
    <StatefulModal
      onClose={onClose}
      onCancel={onCancel}
      onNotify={onNotify}
      entity="job"
      id="sft-run-1"
      description={DESCRIPTION}
      {...props}
      {...extra}
    />
  );
  const view = render(modal());
  return { onClose, onNotify, onCancel, view, user: userEvent.setup() };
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

  it('closes before the request settles', async () => {
    const onCancel = vi.fn(() => new Promise<void>(() => {}));
    const { onClose, onNotify, user } = renderModal({ onCancel });

    await user.click(submitButton());

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(onCancel).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(onNotify).not.toHaveBeenCalled();
  });

  it('cancels once when the submit button is clicked twice', async () => {
    const onCancel = vi.fn(() => new Promise<void>(() => {}));
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(
      <CancelConfirmationModal
        open
        onClose={onClose}
        onCancel={onCancel}
        onNotify={vi.fn()}
        entity="job"
        id="sft-run-1"
        description={DESCRIPTION}
      />
    );

    await user.dblClick(submitButton());

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it('toasts the error after the modal has closed', async () => {
    let rejectRequest: (reason: unknown) => void = () => {};
    const onCancel = vi.fn(
      () =>
        new Promise<void>((_, reject) => {
          rejectRequest = reject;
        })
    );
    const { onClose, onNotify, user } = renderModal({ onCancel });

    await user.click(submitButton());
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(onNotify).not.toHaveBeenCalled();

    rejectRequest(new Error('Job is already finishing.'));

    await waitFor(() =>
      expect(onNotify).toHaveBeenCalledWith('Job is already finishing.', 'error', undefined)
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('still toasts the error when the caller unmounts the modal on close', async () => {
    let rejectRequest: (reason: unknown) => void = () => {};
    const onCancel = vi.fn(
      () =>
        new Promise<void>((_, reject) => {
          rejectRequest = reject;
        })
    );
    const { onNotify, view, user } = renderModal({ onCancel });

    await user.click(submitButton());
    await waitFor(() => expect(onCancel).toHaveBeenCalledTimes(1));
    view.unmount();

    rejectRequest(new Error('Job is already finishing.'));

    await waitFor(() =>
      expect(onNotify).toHaveBeenCalledWith('Job is already finishing.', 'error', undefined)
    );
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
