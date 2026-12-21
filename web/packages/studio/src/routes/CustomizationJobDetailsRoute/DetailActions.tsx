// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CancelConfirmationModal } from '@nemo/common/src/components/CancelConfirmationModal';
import { CANCEL_JOB_DESCRIPTION } from '@nemo/common/src/components/CancelConfirmationModal/constants';
import { DownloadMenu } from '@nemo/common/src/components/DownloadMenu';
import {
  DOWNLOAD_FORMATS,
  useDownloadPayload,
} from '@nemo/common/src/components/DownloadMenu/useDownloadPayload';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { CJobCancellableStatuses } from '@nemo/common/src/constants/query';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { useCustomizationCancelAutomodelJob } from '@nemo/sdk/generated/customizer/automodel-jobs';
import { useCustomizationCancelRlJob } from '@nemo/sdk/generated/customizer/rl-jobs';
import { useCustomizationCancelUnslothJob } from '@nemo/sdk/generated/customizer/unsloth-jobs';
import { getJobsGetJobQueryKey } from '@nemo/sdk/generated/platform/jobs';
import type { HelixJobResponse } from '@nemo/sdk/generated/platform/schema';
import { HelixJobStatus } from '@nemo/sdk/generated/platform/schema/HelixJobStatus';
import { Flex } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { getCustomizationJobStatusQueryKey } from '@studio/hooks/useCustomizationJobStatus';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { SaveTemplateModal } from '@studio/routes/CustomizationJobDetailsRoute/SaveTemplateModal';
import { getNewCustomizationFormRoute } from '@studio/routes/utils';
import { hasMetrics } from '@studio/types/customization';
import { CustomizationBackend, type CustomizationJob } from '@studio/util/customizationBackend';
import { customizationMetricsExport } from '@studio/util/resultExports';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, useState } from 'react';
import { useNavigate } from 'react-router';

interface DetailActionsProps {
  status?: HelixJobStatus;
  /** Training backend of this job, needed to target the correct per-backend cancel endpoint. */
  backend?: CustomizationBackend;
  name: string;
  job?: CustomizationJob;
}

export const DetailActions: FC<DetailActionsProps> = ({ status, backend, name, job }) => {
  const toast = useToast();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const workspace = useWorkspaceFromPath();
  const [savingTemplate, setSavingTemplate] = useState(false);
  const [showCancelModal, setShowCancelModal] = useState(false);

  const cancelMutation = {
    onSuccess: () => {
      toast.success('Job cancelled successfully.');
      queryClient.setQueryData(
        getJobsGetJobQueryKey(workspace, name),
        (oldData: HelixJobResponse | undefined) => {
          if (!oldData) {
            return oldData;
          }
          return { ...oldData, status: HelixJobStatus.cancelled };
        }
      );
      // Per-step state and the derived duration are a separate query; without this they keep
      // showing the pre-cancel pipeline, and its polling has already stopped by now.
      if (backend) {
        void queryClient.invalidateQueries({
          queryKey: getCustomizationJobStatusQueryKey(backend, workspace, name),
        });
      }
    },
  };
  const automodelCancel = useCustomizationCancelAutomodelJob({ mutation: cancelMutation });
  const unslothCancel = useCustomizationCancelUnslothJob({ mutation: cancelMutation });
  const rlCancel = useCustomizationCancelRlJob({ mutation: cancelMutation });

  type CancelJob = (vars: { workspace: string; name: string }) => Promise<unknown>;
  const cancelByBackend: Record<CustomizationBackend, CancelJob> = {
    [CustomizationBackend.automodel]: automodelCancel.mutateAsync,
    [CustomizationBackend.unsloth]: unslothCancel.mutateAsync,
    [CustomizationBackend.rl]: rlCancel.mutateAsync,
  };

  const cancelJob = async () => {
    if (!backend) {
      throw new Error('Unable to determine the training backend for this job.');
    }
    await cancelByBackend[backend]({ workspace, name });
  };

  const isCancellable = status !== undefined && CJobCancellableStatuses.includes(status);

  const statusDetails = job?.status_details;
  const metrics = hasMetrics(statusDetails) ? statusDetails.metrics : undefined;
  const metricsFileName = `${name}-metrics`;
  const noMetrics = !Object.values(metrics ?? {}).some((series) => series?.length);
  const getMetrics = () => customizationMetricsExport({ name, status }, metrics);
  const { download, isDownloading } = useDownloadPayload();

  const cloneJob = () =>
    navigate(getNewCustomizationFormRoute(workspace), { state: { cloneFromJob: job } });

  usePageCommands([
    {
      id: 'customization.clone',
      title: 'Clone customization job',
      keywords: ['copy', 'duplicate', 'rerun', 'fine-tune'],
      perform: cloneJob,
    },
    {
      id: 'customization.save-template',
      title: 'Save as template',
      keywords: ['template', 'reuse', 'preset'],
      enabled: !!job,
      perform: () => setSavingTemplate(true),
    },
    {
      id: 'customization.cancel',
      title: 'Cancel customization job',
      keywords: ['stop', 'abort', 'job'],
      enabled: isCancellable && !!backend,
      perform: () => setShowCancelModal(true),
    },
    ...DOWNLOAD_FORMATS.map(({ format, label }) => ({
      id: `customization.download-${format}`,
      title: `Download metrics as ${label}`,
      keywords: ['export', 'metrics', format],
      enabled: !noMetrics && !isDownloading,
      perform: () => void download(getMetrics, metricsFileName, format),
    })),
  ]);

  return (
    <Flex gap="density-sm" align="center">
      <DownloadMenu
        label="Download metrics"
        fileName={metricsFileName}
        disabled={noMetrics}
        descriptions={{
          json: 'Job details with every metric series',
          jsonl: 'One training step per line',
          csv: 'Training steps as a table, for spreadsheets',
        }}
        getData={getMetrics}
      />
      <QuickActionsMenuRoot
        actions={[
          {
            label: 'Clone',
            onSelect: cloneJob,
          },
          // With Clone: both start a new job from this one.
          ...(job
            ? [
                {
                  label: 'Save as template',
                  onSelect: () => setSavingTemplate(true),
                },
              ]
            : []),
        ]}
        cancelAction={
          isCancellable
            ? { label: 'Cancel Job', disabled: !backend, onSelect: () => setShowCancelModal(true) }
            : undefined
        }
      />
      {showCancelModal && (
        <CancelConfirmationModal
          open
          entity="customization job"
          id={name}
          description={CANCEL_JOB_DESCRIPTION}
          onCancel={cancelJob}
          onClose={() => setShowCancelModal(false)}
        />
      )}

      {/* Mounted only while open, or it reopens holding the last name typed into it. */}
      {job && savingTemplate ? (
        <SaveTemplateModal
          open
          onClose={() => setSavingTemplate(false)}
          workspace={workspace}
          job={job}
          onSaved={(saved) => toast.success(`Saved “${saved}” as a template.`)}
        />
      ) : null}
    </Flex>
  );
};
