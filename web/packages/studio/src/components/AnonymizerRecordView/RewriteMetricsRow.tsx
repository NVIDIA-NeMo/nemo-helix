// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KVPair } from '@nemo/common/src/components/KVPair';
import { Grid } from '@nvidia/foundations-react-core';
import { RewriteFlagBadge } from '@studio/components/AnonymizerRecordView/RewriteFlagBadge';
import {
  formatScore,
  REWRITE_METRIC_LABELS,
  type RewriteMetrics,
} from '@studio/components/AnonymizerRecordView/rewriteMetrics';
import { memo, type FC } from 'react';

interface RewriteMetricsRowProps {
  readonly metrics: RewriteMetrics;
}

export const RewriteMetricsRow: FC<RewriteMetricsRowProps> = memo(({ metrics }) => (
  <Grid cols={{ base: 2, md: 5 }} gap="density-lg">
    <KVPair
      orientation="vertical"
      label={REWRITE_METRIC_LABELS.utilityScore}
      value={formatScore(metrics.utilityScore)}
    />
    <KVPair
      orientation="vertical"
      label={REWRITE_METRIC_LABELS.leakageMass}
      value={formatScore(metrics.leakageMass)}
    />
    <KVPair
      orientation="vertical"
      label={REWRITE_METRIC_LABELS.weightedLeakageRate}
      value={formatScore(metrics.weightedLeakageRate)}
    />
    <KVPair
      orientation="vertical"
      label={REWRITE_METRIC_LABELS.anyHighLeaked}
      value={<RewriteFlagBadge value={metrics.anyHighLeaked} />}
    />
    <KVPair
      orientation="vertical"
      label={REWRITE_METRIC_LABELS.needsHumanReview}
      value={<RewriteFlagBadge value={metrics.needsHumanReview} />}
    />
  </Grid>
));

RewriteMetricsRow.displayName = 'RewriteMetricsRow';
