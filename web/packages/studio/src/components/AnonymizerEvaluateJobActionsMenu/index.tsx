// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useAnnounceCancellation } from '@nemo/common/src/hooks/useAnnounceCancellation';
import {
  getAnonymizerGetEvaluateJobQueryKey,
  getAnonymizerListEvaluateJobsQueryKey,
  useAnonymizerCancelEvaluateJob,
  useAnonymizerDeleteEvaluateJob,
} from '@nemo/sdk/generated/anonymizer/anonymizer';
import type { EvaluateJob } from '@nemo/sdk/generated/anonymizer/schema';
import { JobActionsMenu } from '@studio/components/AnonymizerJobActionsMenu/JobActionsMenu';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useQueryClient } from '@tanstack/react-query';
import type { FC } from 'react';

interface AnonymizerEvaluateJobActionsMenuProps {
  readonly job: EvaluateJob;
  readonly onDeleted?: () => void;
}

export const AnonymizerEvaluateJobActionsMenu: FC<AnonymizerEvaluateJobActionsMenuProps> = ({
  job,
  onDeleted,
}) => {
  const workspace = useWorkspaceFromPath();
  const queryClient = useQueryClient();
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

  return (
    <JobActionsMenu
      job={job}
      entity="Anonymizer evaluation"
      cancelJob={() => cancelJob({ workspace, name: job.name })}
      deleteJob={() => deleteJob({ workspace, name: job.name })}
      onDeleted={onDeleted}
      pageCommands
    />
  );
};
