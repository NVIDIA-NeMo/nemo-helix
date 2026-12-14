// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CancelConfirmationModal } from '@nemo/common/src/components/CancelConfirmationModal';
import { CANCEL_JOB_DESCRIPTION } from '@nemo/common/src/components/CancelConfirmationModal/constants';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import {
  type QuickActionItem,
  QuickActionsMenuRoot,
} from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { CJobCancellableStatuses, CJobDeletableStatuses } from '@nemo/common/src/constants/query';
import { useAnnounceCancellation } from '@nemo/common/src/hooks/useAnnounceCancellation';
import {
  getAnonymizerListRunJobsQueryKey,
  useAnonymizerCancelRunJob,
  useAnonymizerDeleteRunJob,
} from '@nemo/sdk/generated/anonymizer/anonymizer';
import type { RunJob as AnonymizerJob } from '@nemo/sdk/generated/anonymizer/schema';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { getDeleteJobsDescription } from '@studio/constants/platformJobs';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getAnonymizerJobRoute } from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, useCallback, useState } from 'react';
import { useNavigate } from 'react-router';

interface AnonymizerJobActionsMenuProps {
  job: AnonymizerJob;
  includeViewDetails?: boolean;
  onDeleted?: () => void;
  /** Also offer Cancel in the command palette. Set on the details page only. */
  pageCommands?: boolean;
}

export const AnonymizerJobActionsMenu: FC<AnonymizerJobActionsMenuProps> = ({
  job,
  includeViewDetails = false,
  onDeleted,
  pageCommands = false,
}) => {
  const navigate = useNavigate();
  const workspace = useWorkspaceFromPath();
  const queryClient = useQueryClient();
  const [showDeleteModal, setShowDeleteModal] = useState(false);
  const [showCancelModal, setShowCancelModal] = useState(false);
  const announceCancellation = useAnnounceCancellation();

  const cancelJobMutation = useAnonymizerCancelRunJob({
    mutation: {
      onSuccess: (job, variables) => {
        queryClient.resetQueries({
          queryKey: getAnonymizerListRunJobsQueryKey(workspace),
        });
        announceCancellation(variables.workspace, { name: variables.name, status: job.status });
      },
    },
  });

  const { mutateAsync: cancelJob } = cancelJobMutation;

  const handleCancel = useCallback(async () => {
    if (!job.workspace || !job.name) {
      return;
    }
    await cancelJob({ workspace: job.workspace, name: job.name });
  }, [job.workspace, job.name, cancelJob]);

  const deleteJobMutation = useAnonymizerDeleteRunJob({
    mutation: {
      onSuccess: () =>
        queryClient.resetQueries({
          queryKey: getAnonymizerListRunJobsQueryKey(workspace),
        }),
    },
  });

  const handleDelete = async () => {
    if (!job.workspace || !job.name) {
      throw new Error('Cannot delete job: missing workspace or name.');
    }
    try {
      await deleteJobMutation.mutateAsync({ workspace: job.workspace, name: job.name });
    } catch (error) {
      throw new Error(
        `Failed to delete job "${job.name}": ${error instanceof Error ? error.message : 'Unknown error'}`
      );
    }
    onDeleted?.();
    return true;
  };

  const isCancellable = job.status != null && CJobCancellableStatuses.includes(job.status);
  const isDeletable = job.status != null && CJobDeletableStatuses.includes(job.status);

  usePageCommands([
    {
      id: 'job.cancel',
      title: 'Cancel job',
      keywords: ['stop', 'abort'],
      enabled: pageCommands && isCancellable,
      perform: () => setShowCancelModal(true),
    },
  ]);

  const actions: QuickActionItem[] = [
    ...(includeViewDetails
      ? [
          {
            label: 'View details',
            onSelect: () => {
              if (job.name) {
                navigate(getAnonymizerJobRoute(workspace, job.name));
              }
            },
          },
        ]
      : []),
  ];

  return (
    <>
      {(actions.length > 0 || isCancellable || isDeletable) && (
        <QuickActionsMenuRoot
          actions={actions}
          cancelAction={isCancellable ? { onSelect: () => setShowCancelModal(true) } : undefined}
          deleteAction={isDeletable ? { onSelect: () => setShowDeleteModal(true) } : undefined}
        />
      )}
      {showCancelModal && (
        <CancelConfirmationModal
          open
          entity="Anonymizer job"
          id={job.name ?? ''}
          description={CANCEL_JOB_DESCRIPTION}
          onCancel={handleCancel}
          onClose={() => setShowCancelModal(false)}
        />
      )}
      {showDeleteModal && (
        <DeleteConfirmationModal
          open
          entity="Anonymizer job"
          ids={[job.name]}
          description={getDeleteJobsDescription(1)}
          onDelete={handleDelete}
          onClose={() => setShowDeleteModal(false)}
        />
      )}
    </>
  );
};
