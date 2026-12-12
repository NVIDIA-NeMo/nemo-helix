// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { QuickActionItem } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { useAnnounceCancellation } from '@nemo/common/src/hooks/useAnnounceCancellation';
import {
  getAnonymizerListRunJobsQueryKey,
  useAnonymizerCancelRunJob,
  useAnonymizerDeleteRunJob,
} from '@nemo/sdk/generated/anonymizer/anonymizer';
import type { RunJob as AnonymizerJob } from '@nemo/sdk/generated/anonymizer/schema';
import { HelixJobStatus } from '@nemo/sdk/generated/anonymizer/schema/HelixJobStatus';
import { Button } from '@nvidia/foundations-react-core';
import { JobActionsMenu } from '@studio/components/AnonymizerJobActionsMenu/JobActionsMenu';
import { RunAnonymizerEvaluationModal } from '@studio/components/RunAnonymizerEvaluationModal';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getAnonymizerJobRoute } from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, useState } from 'react';
import { useNavigate } from 'react-router';

interface AnonymizerJobActionsMenuProps {
  job: AnonymizerJob;
  includeViewDetails?: boolean;
  includeRunEvaluation?: boolean;
  onDeleted?: () => void;
  /** Also offer Cancel and Run evaluation in the command palette. Set on the details page only. */
  pageCommands?: boolean;
}

export const AnonymizerJobActionsMenu: FC<AnonymizerJobActionsMenuProps> = ({
  job,
  includeViewDetails = false,
  includeRunEvaluation = false,
  onDeleted,
  pageCommands = false,
}) => {
  const navigate = useNavigate();
  const workspace = useWorkspaceFromPath();
  const queryClient = useQueryClient();
  const [showEvaluateModal, setShowEvaluateModal] = useState(false);
  const announceCancellation = useAnnounceCancellation();
  const jobWorkspace = job.workspace ?? workspace;

  const { mutateAsync: cancelJob } = useAnonymizerCancelRunJob({
    mutation: {
      onSuccess: (cancelled, variables) => {
        queryClient.resetQueries({
          queryKey: getAnonymizerListRunJobsQueryKey(workspace),
        });
        announceCancellation(variables.workspace, {
          name: variables.name,
          status: cancelled.status,
        });
      },
    },
  });

  const { mutateAsync: deleteJob } = useAnonymizerDeleteRunJob({
    mutation: {
      onSuccess: () =>
        queryClient.resetQueries({
          queryKey: getAnonymizerListRunJobsQueryKey(workspace),
        }),
    },
  });

  const canRunEvaluation = includeRunEvaluation && job.status === HelixJobStatus.completed;

  const actions: QuickActionItem[] = includeViewDetails
    ? [
        {
          label: 'View details',
          onSelect: () => navigate(getAnonymizerJobRoute(workspace, job.name)),
        },
      ]
    : [];

  return (
    <>
      <JobActionsMenu
        job={job}
        entity="Anonymizer job"
        cancelJob={() => cancelJob({ workspace: jobWorkspace, name: job.name })}
        deleteJob={() => deleteJob({ workspace: jobWorkspace, name: job.name })}
        onDeleted={onDeleted}
        actions={actions}
        pageCommands={pageCommands}
        pageActions={[
          {
            id: 'job.evaluate',
            title: 'Run evaluation',
            keywords: ['judge', 'evaluate'],
            enabled: canRunEvaluation,
            perform: () => setShowEvaluateModal(true),
          },
        ]}
        slotPrimaryAction={
          canRunEvaluation ? (
            <Button color="brand" onClick={() => setShowEvaluateModal(true)}>
              Run Evaluation
            </Button>
          ) : null
        }
      />
      {showEvaluateModal ? (
        <RunAnonymizerEvaluationModal
          workspace={workspace}
          runJob={job}
          onClose={() => setShowEvaluateModal(false)}
        />
      ) : null}
    </>
  );
};
