// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DownloadEvaluationLogsButton } from '@nemo/common/src/components/buttons/DownloadEvaluationLogsButton';
import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { KVPair } from '@nemo/common/src/components/KVPair';
import { formatAbsoluteTimestamp } from '@nemo/common/src/components/RelativeTime/util';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { HelixJobTerminalStatuses } from '@nemo/common/src/constants/query';
import { useLiveSeconds } from '@nemo/common/src/hooks/useLiveSeconds';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { formatDurationMs, formatTimeInSeconds, utcToLocalDate } from '@nemo/common/src/utils/date';
import { pluralize } from '@nemo/common/src/utils/formatters';
import { logger } from '@nemo/common/src/utils/logger';
import { ChartBar, CloseCircle } from '@nemo/icons/icons';
import {
  getEvalsGetEvaluateJobQueryKey,
  useEvalsCancelEvaluateJob,
} from '@nemo/sdk/generated/evals/evals-plugin-jobs-routes';
import type { EvaluateJob } from '@nemo/sdk/generated/evals/schema';
import { useGetEvaluation } from '@nemo/sdk/generated/platform/evaluations';
import { Banner, Button, Flex, Modal, Panel, Stack, Text } from '@nvidia/foundations-react-core';
import { evalRunOutcomeOf } from '@studio/api/evaluation/runOutcome';
import { evalDurationMs } from '@studio/api/evaluation/utils';
import { ButtonLaunchEvaluation } from '@studio/components/evaluation/ButtonLaunchEvaluation';
import { EvalRunOutcomeBanner } from '@studio/components/evaluation/EvalRunOutcomeBanner';
import { ExperimentLinks } from '@studio/components/evaluation/ExperimentLinks';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getFilesetRoute } from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router';

interface DetailsPanelProps {
  evaluationJob?: EvaluateJob;
  error?: boolean;
}

export const DetailsPanel = ({ evaluationJob, error }: DetailsPanelProps) => {
  const navigate = useNavigate();
  const workspace = useWorkspaceFromPath();
  const toast = useToast();
  const queryClient = useQueryClient();
  const [cancelModalOpen, setCancelModalOpen] = useState(false);
  const { mutateAsync: cancelJob, isPending: isCancelling } = useEvalsCancelEvaluateJob();

  const handleRefreshClick = () => {
    navigate(0);
  };

  const handleCancelJob = async () => {
    if (!evaluationJob?.name) return;

    try {
      await cancelJob({ workspace, name: evaluationJob.name });
      toast.success('Job cancellation requested');

      await queryClient.invalidateQueries({
        queryKey: getEvalsGetEvaluateJobQueryKey(workspace, evaluationJob.name),
      });

      setCancelModalOpen(false);
    } catch (error) {
      logger.error('Failed to cancel job', error);
      toast.error('Failed to cancel job. Please try again.');
    }
  };

  const isTerminalStatus =
    evaluationJob?.status && HelixJobTerminalStatuses.includes(evaluationJob.status);
  const canCancelJob = evaluationJob?.status && !isTerminalStatus;
  const liveSeconds = useLiveSeconds({
    startDate: !isTerminalStatus ? utcToLocalDate(evaluationJob?.created_at) : undefined,
  });

  // A finished job has no end time of its own — `updated_at` is stamped at create and on rerun,
  // never on a status change — so the run's length comes from the evaluation it published under.
  // That same evaluation names the Experiment(s) the run belongs to, so it is fetched whatever the
  // status; only the duration waits for a terminal one.
  const publishedEvaluation = evaluationJob?.spec.publication?.intake?.evaluation_id;
  const { data: evaluation, refetch: refetchEvaluation } = useGetEvaluation(
    workspace,
    publishedEvaluation ?? '',
    {
      // No retry: a running job may not have created its evaluation yet, and the 404 is expected.
      query: { enabled: !!workspace && !!publishedEvaluation, retry: false },
    }
  );
  // The query's inputs do not change when the job finishes, so a 404 taken while it ran would stand.
  // Look again once it is terminal; the evaluation exists by then.
  useEffect(() => {
    if (isTerminalStatus && workspace && publishedEvaluation) {
      void refetchEvaluation({ cancelRefetch: false });
    }
  }, [isTerminalStatus, workspace, publishedEvaluation, refetchEvaluation]);
  const durationMs = isTerminalStatus ? evalDurationMs(evaluation?.metadata) : undefined;
  const experiments = evaluation?.experiments;

  if (error || !evaluationJob) {
    return (
      <ErrorMessage
        header="Failed to Load Job"
        message="Unable to load job. Please try again."
        slotFooter={
          <>
            <Button color="neutral" kind="tertiary" onClick={handleRefreshClick}>
              Reload Job
            </Button>
            <ButtonLaunchEvaluation />
          </>
        }
      />
    );
  }

  const {
    status,
    created_at,
    id: evalJobId,
    name: jobName,
    description,
    error_details,
  } = evaluationJob;
  const status_details = evaluationJob.status_details as
    | { message?: string; stage?: string; progress?: number }
    | undefined;

  const runOutcome = evalRunOutcomeOf(evaluationJob.status_details);
  const downloadLogs = (
    <DownloadEvaluationLogsButton
      workspace={workspace}
      jobName={jobName ?? ''}
      size="small"
      kind="secondary"
    />
  );

  const model = evaluationJob.spec.target?.name;
  const targetIsAgent = evaluationJob.spec.target?.format !== undefined;
  const datasetRef =
    typeof evaluationJob.spec.dataset === 'string' ? evaluationJob.spec.dataset : undefined;
  const datasetFileset = datasetRef?.split('#')[0];

  return (
    <>
      <Panel
        elevation="high"
        slotHeading={
          <Flex align="center" justify="between" className="w-full">
            <Flex align="center" gap="2">
              <ChartBar />
              Details
            </Flex>
            {canCancelJob && (
              <Button
                kind="tertiary"
                color="danger"
                size="small"
                onClick={() => setCancelModalOpen(true)}
              >
                <CloseCircle /> Cancel Job
              </Button>
            )}
          </Flex>
        }
      >
        <Stack gap="4">
          <EvalRunOutcomeBanner
            statusDetails={evaluationJob.status_details}
            slotActions={downloadLogs}
          />
          {status === 'error' && !runOutcome?.failed && (
            <Banner kind="inline" status="error" slotActions={downloadLogs}>
              {typeof error_details?.message === 'string'
                ? error_details.message
                : error_details?.message != null
                  ? String(error_details.message)
                  : 'Task has failed due to an error.'}
            </Banner>
          )}
          <KVPair label="Job Name" value={jobName || 'Detail not available'} />
          {description && <KVPair label="Description" value={description} />}
          <KVPair
            label="Status"
            value={
              status ? (
                <Flex align="center" gap="2">
                  <StatusBadge status={status} />
                  {HelixJobTerminalStatuses.includes(status)
                    ? durationMs !== undefined && formatDurationMs(durationMs)
                    : formatTimeInSeconds(liveSeconds)}
                </Flex>
              ) : (
                <Text kind="body/semibold/sm">Detail not available</Text>
              )
            }
          />
          {status_details?.message && (
            <KVPair
              label="Status Details"
              value={
                <Stack gap="1">
                  {status_details.stage && (
                    <Text kind="body/regular/sm">Stage: {String(status_details.stage)}</Text>
                  )}
                  {status_details.progress !== undefined && (
                    <Text kind="body/regular/sm">
                      Progress: {String(status_details.progress.toFixed(2))}%
                    </Text>
                  )}
                  <Text kind="body/regular/sm">{String(status_details.message)}</Text>
                </Stack>
              }
            />
          )}
          <KVPair label="Job ID" value={evalJobId || 'Detail not available'} />
          <KVPair
            label={targetIsAgent ? 'Agent' : 'Model'}
            value={
              model ? (
                <Text kind="body/semibold/sm">{model}</Text>
              ) : (
                <Text kind="body/semibold/sm">Detail not available</Text>
              )
            }
          />
          {datasetFileset && (
            <KVPair
              label="Dataset"
              value={
                <Link
                  to={getFilesetRoute(workspace, datasetFileset)}
                  className="text-primary underline"
                >
                  {datasetRef}
                </Link>
              }
            />
          )}
          {!!experiments?.length && (
            <KVPair
              label={pluralize('Experiment', experiments.length)}
              value={<ExperimentLinks workspace={workspace} experiments={experiments} />}
            />
          )}
          <KVPair
            label="Created"
            value={created_at ? formatAbsoluteTimestamp(created_at) : 'Detail not available'}
          />
        </Stack>
      </Panel>

      {/* Cancel Job Confirmation Modal */}
      <Modal
        open={cancelModalOpen}
        onOpenChange={(open) => !isCancelling && setCancelModalOpen(open)}
        slotHeading={
          <Flex align="center" gap="density-sm">
            <CloseCircle />
            Cancel Evaluation Job
          </Flex>
        }
        slotFooter={
          <Flex justify="end" gap="density-xs" align="center" className="w-full">
            <Button
              onClick={() => setCancelModalOpen(false)}
              kind="tertiary"
              color="neutral"
              disabled={isCancelling}
            >
              Go Back
            </Button>
            <Button color="danger" onClick={handleCancelJob} disabled={isCancelling}>
              {isCancelling ? 'Cancelling...' : 'Cancel Job'}
            </Button>
          </Flex>
        }
      >
        <Stack gap="density-md">
          <Text>
            Are you sure you want to cancel job <strong>{jobName}</strong>?
          </Text>
          <Text>The job will stop processing and cannot be resumed.</Text>
        </Stack>
      </Modal>
    </>
  );
};
