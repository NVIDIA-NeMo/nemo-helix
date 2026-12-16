// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { DownloadMenu } from '@nemo/common/src/components/DownloadMenu';
import {
  DOWNLOAD_FORMATS,
  useDownloadPayload,
} from '@nemo/common/src/components/DownloadMenu/useDownloadPayload';
import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { pluralize } from '@nemo/common/src/utils/formatters';
import { useCompassGetInsight } from '@nemo/sdk/generated/compass/compass-insights';
import { useGetEvaluation } from '@nemo/sdk/generated/platform/evaluations';
import { useGetExperiment } from '@nemo/sdk/generated/platform/experiments';
import type { EvaluationSessionResponse } from '@nemo/sdk/generated/platform/schema';
import { Badge, Card, Flex, PageHeader, Stack, Text } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { EvaluationSessionsDataView } from '@studio/components/dataViews/EvaluationSessionsDataView';
import { listEvaluationSessionsWithModeFallback } from '@studio/components/dataViews/EvaluationSessionsDataView/listEvaluationSessionsWithModeFallback';
import { ExperimentLinks } from '@studio/components/evaluation/ExperimentLinks';
import { Loading } from '@studio/components/Layouts/Loading';
import { OriginatingInsightLink } from '@studio/components/OriginatingInsightLink';
import { OPTIMIZER_ENABLED } from '@studio/constants/environment';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { EvaluationDetailMetrics } from '@studio/routes/EvaluationDetailRoute/EvaluationDetailMetrics';
import { getExperimentDetailRoute, getExperimentRoute } from '@studio/routes/utils';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import { evaluationSessionsExport } from '@studio/util/resultExports';
import type { FC } from 'react';
import { useSearchParams } from 'react-router';

const SESSIONS_PAGE_SIZE = 1000;

/** Every test case of an evaluation, with full input/output payloads. */
const fetchAllSessions = async (workspace: string, evaluationName: string) => {
  const sessions: EvaluationSessionResponse[] = [];
  for (let page = 1; ; page++) {
    const { data, pagination } = await listEvaluationSessionsWithModeFallback(
      workspace,
      evaluationName,
      { page, page_size: SESSIONS_PAGE_SIZE, mode: 'detailed' }
    );
    sessions.push(...data);
    const totalPages = pagination?.total_pages;
    if (data.length < SESSIONS_PAGE_SIZE || (totalPages !== undefined && page >= totalPages)) {
      return sessions;
    }
  }
};

export const EvaluationDetailRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const { experimentName, evaluationName } = useRequiredPathParams([
    ROUTE_PARAMS.experimentName,
    ROUTE_PARAMS.evaluationName,
  ]);
  const [searchParams] = useSearchParams();
  const evidenceId = searchParams.get('evaluationId');
  const evidenceQuery = evidenceId
    ? { retry: false, staleTime: 0, refetchOnMount: 'always' as const }
    : undefined;
  const evaluationQuery = useGetEvaluation(workspace, evaluationName, { query: evidenceQuery });
  const evaluation = evaluationQuery.data;
  // Evaluations reach their originating insight through the owning group's insight_id.
  const experimentQuery = useGetExperiment(workspace, experimentName, { query: evidenceQuery });
  const experiment = experimentQuery.data;
  const insightId = experiment?.insight_id ?? '';
  const { data: insight } = useCompassGetInsight(workspace, insightId, {
    query: { enabled: OPTIMIZER_ENABLED && Boolean(insightId) },
  });
  const showInsightCard = Boolean(insight?.description);

  useBreadcrumbs({
    items: [
      { href: getExperimentRoute(workspace), slotLabel: 'Experiments' },
      {
        href: getExperimentDetailRoute(workspace, experimentName),
        slotLabel: experimentName,
      },
      { slotLabel: evaluationName },
    ],
  });

  const isCheckingEvidence =
    !!evidenceId &&
    ((!evaluationQuery.isFetchedAfterMount && evaluationQuery.isFetching) ||
      (!experimentQuery.isFetchedAfterMount && experimentQuery.isFetching));
  const isEvidenceUnavailable =
    !!evidenceId &&
    (!evaluationQuery.isFetchedAfterMount ||
      !experimentQuery.isFetchedAfterMount ||
      evaluationQuery.isError ||
      experimentQuery.isError ||
      evaluation?.id !== evidenceId ||
      evaluation.workspace !== workspace ||
      evaluation.name !== evaluationName ||
      experiment?.workspace !== workspace ||
      experiment.name !== experimentName ||
      !evaluation.experiment_ids?.includes(experiment.id));

  const downloadFileName = `${evaluationName}-results`;
  const downloadDisabled = !evaluation?.run_count && !evaluation?.test_case_count;
  const getDownloadData = async () =>
    evaluationSessionsExport(evaluation, await fetchAllSessions(workspace, evaluationName));
  const { download, isDownloading } = useDownloadPayload();

  usePageCommands(
    DOWNLOAD_FORMATS.map(({ format, label }) => ({
      id: `evaluation.download-${format}`,
      title: `Download results as ${label}`,
      keywords: ['export', 'results', format],
      enabled: !isCheckingEvidence && !isEvidenceUnavailable && !downloadDisabled && !isDownloading,
      perform: () => void download(getDownloadData, downloadFileName, format),
    }))
  );

  if (isCheckingEvidence) {
    return <Loading description="Checking recorded evaluation..." />;
  }
  if (isEvidenceUnavailable) {
    return (
      <AccessibleTitle title={evaluationName}>
        <ErrorMessage
          header="Recorded evaluation unavailable"
          message="The original evaluation or its experiment is no longer available."
        />
      </AccessibleTitle>
    );
  }

  return (
    <AccessibleTitle title={evaluationName}>
      <Stack className="h-full overflow-auto" gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0"
          slotHeading={evaluationName}
          slotDescription={showInsightCard ? undefined : evaluation?.description || undefined}
          slotActions={
            <DownloadMenu
              fileName={downloadFileName}
              disabled={downloadDisabled}
              getData={getDownloadData}
            />
          }
        />
        {!!evaluation?.experiments?.length && (
          <Flex align="center" gap="density-sm" className="flex-wrap">
            <Text kind="label/regular/sm" className="text-secondary">
              {pluralize('Experiment', evaluation.experiments.length)}
            </Text>
            <ExperimentLinks workspace={workspace} experiments={evaluation.experiments} />
          </Flex>
        )}
        <EvaluationDetailMetrics evaluationName={evaluationName} />
        {showInsightCard ? (
          <Card className="!h-fit">
            <Stack className="gap-density-md">
              <Flex className="items-start justify-between gap-density-md">
                <Text kind="label/bold/lg">Insight description</Text>
                <OriginatingInsightLink insightId={insightId} />
              </Flex>
              <Text kind="body/regular/md">{insight?.description}</Text>
            </Stack>
          </Card>
        ) : null}
        <Stack className="min-h-[480px] flex-1 gap-4 border-t border-base pt-4">
          <div className="flex items-center gap-3">
            <Text kind="title/sm">Test cases</Text>
            {evaluation?.run_count !== undefined && (
              <Badge color="gray" kind="solid" className="text-sm">
                {evaluation.run_count}
              </Badge>
            )}
          </div>
          <EvaluationSessionsDataView
            evaluationName={evaluationName}
            experimentName={experimentName}
          />
        </Stack>
      </Stack>
    </AccessibleTitle>
  );
};
