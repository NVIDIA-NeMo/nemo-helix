// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  CancelConfirmationModal,
  type CancelConfirmationModalProps,
} from '@nemo/common/src/components/CancelConfirmationModal/index';
import type { NotifyType } from '@nemo/common/src/providers/toast/types';
import { Button, Stack, Text } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { useState } from 'react';

type StoryArgs = Omit<CancelConfirmationModalProps, 'open' | 'onClose' | 'onNotify'>;

const CancelConfirmationModalDemo = (args: StoryArgs) => {
  const [open, setOpen] = useState(true);
  const [lastNotification, setLastNotification] = useState<string>();

  const notify = (message: string, type: NotifyType = 'info') => {
    setLastNotification(`${type}: ${message}`);
  };

  return (
    <Stack gap="density-md" className="items-start">
      <Button onClick={() => setOpen(true)}>Open dialog</Button>
      {lastNotification && <Text>Last notification: {lastNotification}</Text>}
      <CancelConfirmationModal
        {...args}
        open={open}
        onClose={() => setOpen(false)}
        onNotify={notify}
      />
    </Stack>
  );
};

const DELAY_MS = 1500;

const succeed = () => Promise.resolve();

const failAfterDelay = (reason: unknown) => () =>
  new Promise<void>((_, reject) => {
    setTimeout(() => reject(reason), DELAY_MS);
  });

const meta: Meta<StoryArgs> = {
  title: 'Studio Common/CancelConfirmationModal',
  render: (args) => <CancelConfirmationModalDemo {...args} />,
  args: {
    onCancel: succeed,
    entity: 'job',
    id: 'sft-llama-3.1-8b-20261201',
    description:
      'Cancelling stops this job and can’t be undone. A cancelled job can’t be resumed or rerun, but it can still be deleted.',
  },
  argTypes: {
    onCancel: { control: false },
  },
};

export default meta;

type Story = StoryObj<StoryArgs>;

export const Default: Story = {};

export const NamedEntity: Story = {
  args: {
    entity: 'Data Designer job',
    id: 'synthetic-support-tickets',
  },
};

export const LongId: Story = {
  args: {
    entity: 'Safe Synthesizer job',
    id: 'safe-synth-customer-support-conversations-2026-11-redacted-export-part-0001',
  },
};

export const Failure: Story = {
  args: {
    onCancel: failAfterDelay(new Error('Job is already finishing and can no longer be cancelled.')),
  },
};

export const FailureWithoutMessage: Story = {
  args: {
    onCancel: failAfterDelay(undefined),
  },
};
