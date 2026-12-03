// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ControlledTextArea } from '@nemo/common/src/components/form/ControlledTextArea';
import { ControlledTextInput } from '@nemo/common/src/components/form/ControlledTextInput';
import { FormModal } from '@nemo/common/src/components/FormModal';
import { Stack } from '@nvidia/foundations-react-core';
import type { FC } from 'react';
import { useForm } from 'react-hook-form';

interface ResolveInsightModalProps {
  onClose: () => void;
  onResolve: (name?: string, note?: string) => void;
  pending: boolean;
}

export const ResolveInsightModal: FC<ResolveInsightModalProps> = ({
  onClose,
  onResolve,
  pending,
}) => {
  const { control, handleSubmit } = useForm({ defaultValues: { name: '', note: '' } });
  return (
    <FormModal
      open
      title="Resolve insight"
      submitButtonText="Resolve"
      onClose={onClose}
      loading={pending}
      disabled={pending}
      onSubmit={handleSubmit(({ name, note }) =>
        onResolve(name.trim() || undefined, note.trim() || undefined)
      )}
    >
      <Stack gap="density-lg">
        <ControlledTextInput
          useControllerProps={{ control, name: 'name' }}
          label="Intake evaluation name (optional)"
        />
        <ControlledTextArea
          useControllerProps={{ control, name: 'note' }}
          label="Resolution note (optional)"
        />
      </Stack>
    </FormModal>
  );
};
