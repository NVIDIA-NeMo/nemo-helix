// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CancelConfirmationModal } from '@nemo/common/src/components/CancelConfirmationModal';
import { CANCEL_JOB_DESCRIPTION } from '@nemo/common/src/components/CancelConfirmationModal/constants';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { CJobCancellableStatuses, CJobDeletableStatuses } from '@nemo/common/src/constants/query';
import { useAnnounceCancellation } from '@nemo/common/src/hooks/useAnnounceCancellation';
import {
  getAnonymizerGetEvaluateJobQueryKey,
  getAnonymizerListEvaluateJobsQueryKey,
  useAnonymizerCancelEvaluateJob,
  useAnonymizerDeleteEvaluateJob,
} from '@nemo/sdk/generated/anonymizer/anonymizer';
import type { EvaluateJob } from '@nemo/sdk/generated/anonymizer/schema';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { getDeleteJobsDescription } from '@studio/constants/platformJobs';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, useState } from 'react';

interface AnonymizerEvaluateJobActionsMenuProps {
  readonly workspace: string;
  readonly job: EvaluateJob;
  readonly onDeleted?: () => void;
}

export const AnonymizerEvaluateJobActionsMenu: FC<AnonymizerEvaluateJobActionsMenuProps> = ({
  workspace,
  job,
  onDeleted,
}) => {
  const queryClient = useQueryClient();
  const [showCancelModal, setShowCancelModal] = useState(false);
  const [showDeleteModal, setShowDeleteModal] = useState(false);
  const announceCancellation = useAnnounceCancellation();

  const { mutateAsync: cancelJob } = useAnonymizerCancelEvaluateJob({
    mutation: {
      onSuccess: (cancelled, variables) => {
        queryClient.invalidateQueries({
          queryKey: getAnonymizerGetEvaluateJobQueryKey(workspace, variables.name),
        });
        queryClient.invalidateQueries({
          queryKey: getAnonymizerListEvaluateJobsQueryKey(workspace),
        });
        announceCancellation(variables.workspace, {
          name: variables.name,
          status: cancelled.status,
        });
      },
    },
  });

  const { mutateAsync: deleteJob } = useAnonymizerDeleteEvaluateJob({
    mutation: {
      onSuccess: () =>
        queryClient.resetQueries({
          queryKey: getAnonymizerListEvaluateJobsQueryKey(workspace),
        }),
    },
  });

  const handleDelete = async () => {
    await deleteJob({ workspace, name: job.name });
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
      enabled: isCancellable,
      perform: () => setShowCancelModal(true),
    },
  ]);

  return (
    <>
      {isCancellable || isDeletable ? (
        <QuickActionsMenuRoot
          actions={[]}
          cancelAction={isCancellable ? { onSelect: () => setShowCancelModal(true) } : undefined}
          deleteAction={isDeletable ? { onSelect: () => setShowDeleteModal(true) } : undefined}
        />
      ) : null}
      {showCancelModal ? (
        <CancelConfirmationModal
          open
          entity="Anonymizer evaluation"
          id={job.name}
          description={CANCEL_JOB_DESCRIPTION}
          onCancel={async () => {
            await cancelJob({ workspace, name: job.name });
          }}
          onClose={() => setShowCancelModal(false)}
        />
      ) : null}
      {showDeleteModal ? (
        <DeleteConfirmationModal
          open
          entity="Anonymizer evaluation"
          ids={[job.name]}
          description={getDeleteJobsDescription(1)}
          onDelete={handleDelete}
          onClose={() => setShowDeleteModal(false)}
        />
      ) : null}
    </>
  );
};
