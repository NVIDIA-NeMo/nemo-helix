// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ConfirmationModal } from '@nemo/common/src/components/ConfirmationModal';
import type { FormModalProps } from '@nemo/common/src/components/FormModal';
import type { NotifyFn } from '@nemo/common/src/providers/toast/types';
import type { FC } from 'react';

export interface CancelConfirmationModalProps extends Pick<FormModalProps, 'open' | 'onClose'> {
  entity: string;
  id: string;
  description: string;
  onCancel: () => Promise<void>;
  onNotify?: NotifyFn;
}

const capitalizeWords = (text: string) =>
  text.replace(/(^|\s)(\S)/g, (_, space: string, char: string) => `${space}${char.toUpperCase()}`);

export const CancelConfirmationModal: FC<CancelConfirmationModalProps> = ({
  entity,
  id,
  onCancel,
  ...rest
}) => (
  <ConfirmationModal
    {...rest}
    title={`Cancel ${entity} '${id}'?`}
    onConfirm={async () => {
      await onCancel();
      return true;
    }}
    closeOnConfirm
    submitButtonText={`Cancel ${capitalizeWords(entity)}`}
    submitButtonColor="danger"
    initialFocus="cancel"
    errorText={`Couldn't cancel ${entity} '${id}'.`}
    suppressResultToasts
  />
);
