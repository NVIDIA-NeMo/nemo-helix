// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ConfirmationModal } from '@nemo/common/src/components/ConfirmationModal';
import { DeleteIdList } from '@nemo/common/src/components/DeleteConfirmationModal/DeleteIdList';
import type { FormModalProps } from '@nemo/common/src/components/FormModal';
import type { NotifyFn } from '@nemo/common/src/providers/toast/types';
import type { FC } from 'react';

export type DeleteVerb = 'delete' | 'remove';

const VERB_COPY: Record<DeleteVerb, { action: string; past: string }> = {
  delete: { action: 'Delete', past: 'Deleted' },
  remove: { action: 'Remove', past: 'Removed' },
};

export interface DeleteModalProps extends Pick<FormModalProps, 'open' | 'onClose'> {
  onDelete: () => boolean | Promise<boolean>;
  entity: string;
  entityPlural?: string;
  ids: readonly string[];
  verb?: DeleteVerb;
  description: string;
  successText?: string;
  errorText?: string;
  suppressResultToasts?: boolean;
  /** Where result messages go. Defaults to the surrounding ToastProvider; plugins pass `host.notifications.notify`. */
  onNotify?: NotifyFn;
}

const capitalizeWords = (text: string) =>
  text.replace(/(^|\s)(\S)/g, (_, space: string, char: string) => `${space}${char.toUpperCase()}`);

const describeTarget = (entity: string, entityPlural: string, ids: readonly string[]) => {
  const [firstId] = ids;
  const isBulk = ids.length > 1;
  const isSingle = !isBulk && firstId !== undefined;
  const countTarget = `${ids.length} ${entityPlural}`;
  return {
    isBulk,
    target: isSingle ? `${entity} '${firstId}'` : countTarget,
    buttonTarget: capitalizeWords(isSingle ? entity : countTarget),
  };
};

export const DeleteConfirmationModal: FC<DeleteModalProps> = ({
  onDelete,
  entity,
  entityPlural = `${entity}s`,
  ids = [],
  verb = 'delete',
  successText,
  errorText,
  ...rest
}) => {
  const { action, past } = VERB_COPY[verb];
  const { isBulk, target, buttonTarget } = describeTarget(entity, entityPlural, ids);

  return (
    <ConfirmationModal
      {...rest}
      title={`${action} ${target}?`}
      onConfirm={onDelete}
      submitButtonText={`${action} ${buttonTarget}`}
      submitButtonColor="danger"
      initialFocus="cancel"
      successText={successText ?? `${past} ${target}.`}
      errorText={errorText ?? `Couldn't ${verb} ${target}.`}
    >
      {isBulk && <DeleteIdList ids={ids} />}
    </ConfirmationModal>
  );
};
