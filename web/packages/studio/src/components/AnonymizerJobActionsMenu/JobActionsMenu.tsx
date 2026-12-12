// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CancelConfirmationModal } from '@nemo/common/src/components/CancelConfirmationModal';
import { CANCEL_JOB_DESCRIPTION } from '@nemo/common/src/components/CancelConfirmationModal/constants';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import {
  type QuickActionItem,
  QuickActionsMenuRoot,
} from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { CJobCancellableStatuses, CJobDeletableStatuses } from '@nemo/common/src/constants/query';
import type { EvaluateJob, RunJob } from '@nemo/sdk/generated/anonymizer/schema';
import { Flex } from '@nvidia/foundations-react-core';
import { type PageAction, usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { getDeleteJobsDescription } from '@studio/constants/platformJobs';
import { type FC, type ReactNode, useState } from 'react';

interface JobActionsMenuProps {
  readonly job: RunJob | EvaluateJob;
  readonly entity: string;
  readonly cancelJob: () => Promise<unknown>;
  readonly deleteJob: () => Promise<unknown>;
  readonly onDeleted?: () => void;
  readonly actions?: QuickActionItem[];
  readonly slotPrimaryAction?: ReactNode;
  /** Also offer these actions in the command palette. Set on the details page only. */
  readonly pageCommands?: boolean;
  readonly pageActions?: readonly PageAction[];
}

export const JobActionsMenu: FC<JobActionsMenuProps> = ({
  job,
  entity,
  cancelJob,
  deleteJob,
  onDeleted,
  actions = [],
  slotPrimaryAction,
  pageCommands = false,
  pageActions = [],
}) => {
  const [showCancelModal, setShowCancelModal] = useState(false);
  const [showDeleteModal, setShowDeleteModal] = useState(false);

  const isCancellable = job.status != null && CJobCancellableStatuses.includes(job.status);
  const isDeletable = job.status != null && CJobDeletableStatuses.includes(job.status);

  usePageCommands(
    [
      {
        id: 'job.cancel',
        title: 'Cancel job',
        keywords: ['stop', 'abort'],
        enabled: isCancellable,
        perform: () => setShowCancelModal(true),
      },
      ...pageActions,
    ].map((action) => ({ ...action, enabled: pageCommands && action.enabled !== false }))
  );

  const handleCancel = async () => {
    await cancelJob();
  };

  const handleDelete = async () => {
    try {
      await deleteJob();
    } catch (error) {
      throw new Error(
        `Failed to delete job "${job.name}": ${error instanceof Error ? error.message : 'Unknown error'}`
      );
    }
    onDeleted?.();
    return true;
  };

  return (
    <>
      <Flex align="center" gap="density-sm">
        {slotPrimaryAction}
        {actions.length > 0 || isCancellable || isDeletable ? (
          <QuickActionsMenuRoot
            actions={actions}
            cancelAction={isCancellable ? { onSelect: () => setShowCancelModal(true) } : undefined}
            deleteAction={isDeletable ? { onSelect: () => setShowDeleteModal(true) } : undefined}
          />
        ) : null}
      </Flex>
      {showCancelModal ? (
        <CancelConfirmationModal
          open
          entity={entity}
          id={job.name}
          description={CANCEL_JOB_DESCRIPTION}
          onCancel={handleCancel}
          onClose={() => setShowCancelModal(false)}
        />
      ) : null}
      {showDeleteModal ? (
        <DeleteConfirmationModal
          open
          entity={entity}
          ids={[job.name]}
          description={getDeleteJobsDescription(1)}
          onDelete={handleDelete}
          onClose={() => setShowDeleteModal(false)}
        />
      ) : null}
    </>
  );
};
