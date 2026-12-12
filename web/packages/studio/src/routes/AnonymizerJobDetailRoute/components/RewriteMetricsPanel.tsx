// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { StatTile } from '@nemo/common/src/components/StatTile';
import { Banner, Grid, Panel, Spinner, Stack, Text } from '@nvidia/foundations-react-core';
import {
  formatScore,
  REWRITE_METRIC_LABELS,
  UNAVAILABLE,
  type RewriteMetricsSummary,
} from '@studio/components/AnonymizerRecordView/rewriteMetrics';
import { useRewriteMetricsSummary } from '@studio/routes/AnonymizerJobDetailRoute/useRewriteMetricsSummary';
import type { FC, ReactNode } from 'react';

interface RewriteMetricsPanelProps {
  readonly workspace: string;
  readonly artifactUrl: string | undefined;
}

const formatCount = (value: number | null): string => {
  if (value === null) {
    return UNAVAILABLE;
  }
  return value.toLocaleString();
};

const SummaryTiles: FC<{ readonly summary: RewriteMetricsSummary }> = ({ summary }) => (
  <Stack gap="density-md">
    <Grid cols={{ base: 2, md: 3, xl: 6 }} gap="density-lg">
      <StatTile variant="metric" label="Records" value={formatCount(summary.records)} />
      <StatTile
        variant="metric"
        label={REWRITE_METRIC_LABELS.needsHumanReview}
        value={formatCount(summary.needsHumanReview)}
        status={summary.needsHumanReview ? 'warning' : undefined}
      />
      <StatTile
        variant="metric"
        label={REWRITE_METRIC_LABELS.anyHighLeaked}
        value={formatCount(summary.anyHighLeaked)}
        status={summary.anyHighLeaked ? 'error' : undefined}
      />
      <StatTile variant="metric" label="Avg utility" value={formatScore(summary.meanUtility)} />
      <StatTile
        variant="metric"
        label="Median utility"
        value={formatScore(summary.medianUtility)}
      />
      <StatTile
        variant="metric"
        label="Avg leakage mass"
        value={formatScore(summary.meanLeakageMass)}
      />
    </Grid>
    <Text kind="body/regular/sm">
      Across all {summary.records.toLocaleString()} records. Higher utility means more meaning was
      preserved; lower leakage means less sensitive information remains.
    </Text>
  </Stack>
);

export const RewriteMetricsPanel: FC<RewriteMetricsPanelProps> = ({ workspace, artifactUrl }) => {
  const { summary, isLoading, error } = useRewriteMetricsSummary(workspace, artifactUrl);

  let content: ReactNode;
  if (error) {
    content = (
      <Banner kind="inline" status="error">
        Could not load the rewrite metrics.
      </Banner>
    );
  } else if (isLoading) {
    content = <Spinner aria-label="Loading rewrite metrics" />;
  } else if (summary?.records) {
    content = <SummaryTiles summary={summary} />;
  } else {
    content = <Text kind="body/regular/md">No rewrite metrics available for this job.</Text>;
  }

  return (
    <Panel slotHeading="Rewrite Metrics" elevation="high" density="compact">
      {content}
    </Panel>
  );
};
