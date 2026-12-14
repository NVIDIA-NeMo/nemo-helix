// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { type ActionMenuItem, ActionsMenu } from '@nemo/common/src/components/ActionsMenu';
import { CancelConfirmationModal } from '@nemo/common/src/components/CancelConfirmationModal';
import { CANCEL_JOB_DESCRIPTION } from '@nemo/common/src/components/CancelConfirmationModal/constants';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { CJobCancellableStatuses, CJobDeletableStatuses } from '@nemo/common/src/constants/query';
import { useAnnounceCancellation } from '@nemo/common/src/hooks/useAnnounceCancellation';
import {
  getDataDesignerListCreateJobsQueryKey,
  useDataDesignerCancelCreateJob,
  useDataDesignerDeleteCreateJob,
} from '@nemo/sdk/generated/data-designer/data-designer';
import type { CreateJob as DataDesignerJob } from '@nemo/sdk/generated/data-designer/schema';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { buildClonedJobRequest } from '@studio/components/NewDataDesignerJobForm/utils';
import { getDeleteJobsDescription } from '@studio/constants/platformJobs';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getDataDesignerJobBuildRoute, getDataDesignerJobDetailsRoute } from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, useCallback, useState } from 'react';
import { useNavigate } from 'react-router';

interface DataDesignerJobActionsMenuProps {
  job: DataDesignerJob;
  /** 'icon' renders the ellipsis trigger (tables); 'labeled' renders an "Actions" button (details page). */
  variant?: 'icon' | 'labeled';
  /** Page-specific actions listed above the job-level ones, e.g. Transform and Split. */
  additionalActions?: ActionMenuItem[];
  /** Include a "View details" entry. Used in the table row, omitted on the details page. */
  includeViewDetails?: boolean;
  /** When provided, adds a "View config" entry that invokes this callback. */
  onViewConfig?: () => void;
  /** Called after the job is successfully deleted, e.g. to navigate away from the details page. */
  onDeleted?: () => void;
  /** Also offer View config, Clone and Cancel in the command palette. Set on the details page only. */
  pageCommands?: boolean;
}

/**
 * Actions menu for a single Data Designer job: any caller-supplied actions, View details
 * (optional), Clone, Cancel (when cancellable), and Delete. Shared by the jobs table and the job details page so both
 * expose the same actions. Owns its own delete and cancel-confirmation modals.
 */
export const DataDesignerJobActionsMenu: FC<DataDesignerJobActionsMenuProps> = ({
  job,
  variant = 'icon',
  additionalActions = [],
  includeViewDetails = false,
  onViewConfig,
  onDeleted,
  pageCommands = false,
}) => {
  const navigate = useNavigate();
  const workspace = useWorkspaceFromPath();
  const queryClient = useQueryClient();
  const [showDeleteModal, setShowDeleteModal] = useState(false);
  const [showCancelModal, setShowCancelModal] = useState(false);
  const announceCancellation = useAnnounceCancellation();

  const cancelJobMutation = useDataDesignerCancelCreateJob({
    mutation: {
      onSuccess: (job, variables) => {
        queryClient.resetQueries({
          queryKey: getDataDesignerListCreateJobsQueryKey(workspace),
        });
        announceCancellation(variables.workspace, { name: variables.name, status: job.status });
      },
    },
  });

  const handleClone = useCallback(() => {
    const cloneJobRequest = buildClonedJobRequest(job);
    if (!cloneJobRequest) {
      return;
    }
    navigate(getDataDesignerJobBuildRoute(workspace), {
      state: { cloneJobRequest },
    });
  }, [job, navigate, workspace]);

  const handleCancel = useCallback(async () => {
    if (!job.workspace || !job.name) {
      return;
    }
    await cancelJobMutation.mutateAsync({ workspace: job.workspace, name: job.name });
  }, [job.workspace, job.name, cancelJobMutation]);

  const deleteJobMutation = useDataDesignerDeleteCreateJob({
    mutation: {
      onSuccess: () =>
        queryClient.resetQueries({
          queryKey: getDataDesignerListCreateJobsQueryKey(workspace),
        }),
    },
  });

  const handleDelete = async () => {
    if (job.workspace && job.name) {
      try {
        await deleteJobMutation.mutateAsync({ workspace: job.workspace, name: job.name });
      } catch (error) {
        throw new Error(
          `Failed to delete job "${job.name}": ${error instanceof Error ? error.message : 'Unknown error'}`
        );
      }
    }
    onDeleted?.();
    return true;
  };

  const isCancellable = job.status != null && CJobCancellableStatuses.includes(job.status);
  const isDeletable = job.status != null && CJobDeletableStatuses.includes(job.status);

  usePageCommands([
    {
      id: 'job.view-config',
      title: 'View config',
      keywords: ['configuration', 'settings', 'yaml'],
      enabled: pageCommands && !!onViewConfig,
      perform: () => onViewConfig?.(),
    },
    {
      id: 'job.clone',
      title: 'Clone job',
      keywords: ['copy', 'duplicate'],
      enabled: pageCommands,
      perform: handleClone,
    },
    {
      id: 'job.cancel',
      title: 'Cancel job',
      keywords: ['stop', 'abort'],
      enabled: pageCommands && isCancellable,
      perform: () => setShowCancelModal(true),
    },
  ]);

  const actions: ActionMenuItem[] = [
    ...additionalActions,
    ...(includeViewDetails
      ? [
          {
            label: 'View details',
            onSelect: () => {
              if (job.name) {
                navigate(getDataDesignerJobDetailsRoute(workspace, job.name));
              }
            },
          },
        ]
      : []),
    ...(onViewConfig
      ? [
          {
            label: 'View config',
            onSelect: onViewConfig,
          },
        ]
      : []),
    {
      label: 'Clone',
      onSelect: handleClone,
    },
  ];
  const cancelAction = isCancellable ? { onSelect: () => setShowCancelModal(true) } : undefined;
  const deleteAction = isDeletable ? { onSelect: () => setShowDeleteModal(true) } : undefined;

  return (
    <>
      {variant === 'labeled' ? (
        <ActionsMenu
          actions={actions}
          cancelAction={cancelAction}
          deleteAction={deleteAction}
          label="Actions"
        />
      ) : (
        <QuickActionsMenuRoot
          actions={actions}
          cancelAction={cancelAction}
          deleteAction={deleteAction}
        />
      )}
      {showDeleteModal && (
        <DeleteConfirmationModal
          open
          entity="Data Designer job"
          ids={[job.name]}
          description={getDeleteJobsDescription(1)}
          onDelete={handleDelete}
          onClose={() => setShowDeleteModal(false)}
        />
      )}
      {showCancelModal && (
        <CancelConfirmationModal
          open
          entity="Data Designer job"
          id={job.name ?? ''}
          description={CANCEL_JOB_DESCRIPTION}
          onCancel={handleCancel}
          onClose={() => setShowCancelModal(false)}
        />
      )}
    </>
  );
};
