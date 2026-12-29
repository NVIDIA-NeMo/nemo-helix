// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { Chart, ChartScatterplot, Pencil, Star, LayoutDetail } from '@nemo/icons/icons';
import { useCompassGetInsight } from '@nemo/sdk/generated/compass/compass-insights';
import { useGetExperiment } from '@nemo/sdk/generated/platform/experiments';
import { Button, Card, Flex, PageHeader, Stack, Text } from '@nvidia/foundations-react-core';
import {
  isTrendChoiceCurrent,
  resolveTrendVisible,
  type TrendVisibilityChoice,
  trendVisibilityStorageKey,
} from '@studio/components/charts/ExperimentTrendChart/visibility';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ExperimentDataView } from '@studio/components/dataViews/ExperimentDataView';
import { experimentSettingsMutationKey } from '@studio/components/evaluation/experimentSettings';
import { ExperimentDeleteButton } from '@studio/components/ExperimentDeleteButton';
import { ExperimentEditModal } from '@studio/components/ExperimentEditModal';
import { OriginatingInsightLink } from '@studio/components/OriginatingInsightLink';
import { OPTIMIZER_ENABLED } from '@studio/constants/environment';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { ExperimentMetrics } from '@studio/routes/ExperimentDetailRoute/ExperimentMetrics';
import { getExperimentRoute } from '@studio/routes/utils';
import { useLocalStorage } from '@studio/util/hooks/useLocalStorage';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import { useIsMutating } from '@tanstack/react-query';
import { type FC, useEffect, useState } from 'react';
import { useNavigate } from 'react-router';

export const ExperimentDetailRoute: FC = () => {
  const navigate = useNavigate();
  const workspace = useWorkspaceFromPath();
  const { experimentName } = useRequiredPathParams([ROUTE_PARAMS.experimentName]);
  const { data: group, error } = useGetExperiment(workspace, experimentName);
  // The insight is a group-level concept, reached via the group's insight_id.
  const { data: insight } = useCompassGetInsight(workspace, group?.insight_id ?? '', {
    query: { enabled: OPTIMIZER_ENABLED && Boolean(group?.insight_id) },
  });
  const [editOpen, setEditOpen] = useState(false);

  // Pareto (cost-vs-accuracy) view visibility, persisted per group. Hidden by default.
  const [storedParetoVisible, setParetoVisible] = useLocalStorage<boolean>(
    `nemo-studio:experiment-pareto:${group?.id ?? ''}`,
    false
  );
  const paretoVisible = storedParetoVisible ?? false;

  const [storedCompareVisible, setCompareVisible] = useLocalStorage<boolean>(
    `nemo-studio:experiment-compare:${group?.id ?? ''}`,
    false
  );
  const compareVisible = storedCompareVisible ?? false;

  // Over-time trend visibility. The default is the experiment's own `show_evaluations_over_time`
  // flag — a flagged experiment is one whose owner has said its evaluations are comparable, so the
  // chart is worth showing unasked. A viewer's own toggle wins, but only until the flag changes;
  // `resolveTrendVisible` retires the stored choice at that point so the owner's edit takes effect.
  const [storedTrendChoice, setTrendChoice, clearTrendChoice] =
    useLocalStorage<TrendVisibilityChoice>(trendVisibilityStorageKey(group?.id));
  const trendFlag = Boolean(group?.show_evaluations_over_time);
  const trendVisible = resolveTrendVisible(storedTrendChoice, trendFlag);
  const settingsPending =
    useIsMutating({
      mutationKey: experimentSettingsMutationKey(workspace, experimentName),
      exact: true,
    }) > 0;

  // Drop a choice the flag has moved out from under, rather than leaving it suspended: the stamp
  // lines up again if the flag is turned off and back on, which would revive a choice the owner has
  // twice overruled. Gated on `group` because the flag reads false until it loads, which would
  // otherwise look like a mismatch and delete a live choice on every mount. An optimistic flag
  // change affects visibility immediately but must not delete the choice before confirmation.
  useEffect(() => {
    if (!group || settingsPending || storedTrendChoice === undefined) {
      return;
    }
    if (!isTrendChoiceCurrent(storedTrendChoice, trendFlag)) {
      clearTrendChoice();
    }
  }, [group, settingsPending, storedTrendChoice, trendFlag, clearTrendChoice]);

  const toggleTrend = () => setTrendChoice({ visible: !trendVisible, flag: trendFlag });
  const togglePareto = () => setParetoVisible(!paretoVisible);
  const toggleCompare = () => setCompareVisible(!compareVisible);

  // Same gates as the buttons: Edit needs the experiment, the view toggles render with its evaluations.
  const showsEvaluations = !!group;
  usePageCommands([
    {
      id: 'experiment.edit',
      title: 'Edit experiment',
      keywords: ['update', 'rename', 'description'],
      enabled: !!group,
      perform: () => setEditOpen(true),
    },
    {
      id: 'experiment.toggle-trend',
      title: trendVisible ? 'Hide evaluations over time' : 'Show evaluations over time',
      keywords: ['trend', 'chart'],
      enabled: showsEvaluations,
      perform: toggleTrend,
    },
    {
      id: 'experiment.toggle-pareto',
      title: paretoVisible ? 'Hide Pareto view' : 'Show Pareto view',
      keywords: ['cost', 'accuracy', 'chart', 'scatter'],
      enabled: showsEvaluations,
      perform: togglePareto,
    },
    {
      id: 'experiment.toggle-scorecard',
      title: compareVisible ? 'Hide scorecard' : 'Show scorecard',
      keywords: ['compare', 'scores'],
      enabled: showsEvaluations,
      perform: toggleCompare,
    },
  ]);

  useBreadcrumbs({
    items: [
      { href: getExperimentRoute(workspace), slotLabel: 'Experiments' },
      { slotLabel: experimentName },
    ],
  });

  return (
    <AccessibleTitle title={experimentName}>
      <Stack className="h-full overflow-auto" gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0"
          slotHeading={
            group?.is_favorite ? (
              <Flex align="center" gap="density-sm">
                <Star
                  size="24"
                  className="text-brand shrink-0"
                  fill="currentColor"
                  aria-label="Favorite"
                />
                {experimentName}
              </Flex>
            ) : (
              experimentName
            )
          }
          slotDescription={group?.description || undefined}
          slotActions={
            <Flex gap="density-sm">
              <Button kind="secondary" disabled={!group} onClick={() => setEditOpen(true)}>
                <Pencil />
                Edit
              </Button>
              {group && (
                <ExperimentDeleteButton
                  workspace={workspace}
                  name={group.name}
                  onDeleted={() => navigate(getExperimentRoute(workspace))}
                />
              )}
            </Flex>
          }
        />
        {error && !group ? (
          <ErrorMessage message="Failed to load experiment." />
        ) : (
          <>
            {group && (
              <ExperimentEditModal
                open={editOpen}
                onClose={() => setEditOpen(false)}
                workspace={workspace}
                group={group}
              />
            )}
            <ExperimentMetrics experimentName={experimentName} />
            {(insight?.description || group?.summary) && (
              <div className="flex items-start gap-density-lg">
                {insight?.description ? (
                  <Card className="min-w-0 flex-1">
                    <Stack className="gap-density-md">
                      <Flex className="items-start justify-between gap-density-md">
                        <Text kind="label/bold/lg">Insight description</Text>
                        <OriginatingInsightLink insightId={insight.id} />
                      </Flex>
                      <Text kind="body/regular/md">{insight.description}</Text>
                    </Stack>
                  </Card>
                ) : null}
                {group?.summary ? (
                  <Card className="min-w-0 flex-1">
                    <Stack className="gap-density-md">
                      <Text kind="title/sm">Summary</Text>
                      <Text kind="body/regular/md">{group.summary}</Text>
                    </Stack>
                  </Card>
                ) : null}
              </div>
            )}
            <div className="flex flex-col gap-4 border-t border-base pt-4">
              <div className="flex items-center gap-3">
                <Text kind="title/sm">Evaluations</Text>
                {group && (
                  <>
                    <Button kind="tertiary" aria-pressed={trendVisible} onClick={toggleTrend}>
                      <Chart width={12} height={12} className="text-brand" />
                      {trendVisible ? 'Hide over time' : 'Over time'}
                    </Button>
                    <Button kind="tertiary" aria-pressed={paretoVisible} onClick={togglePareto}>
                      <ChartScatterplot width={12} height={12} className="text-brand" />
                      {paretoVisible ? 'Hide Pareto' : 'Pareto view'}
                    </Button>
                    <Button kind="tertiary" aria-pressed={compareVisible} onClick={toggleCompare}>
                      <LayoutDetail width={12} height={12} className="text-brand" />
                      {compareVisible ? 'Hide scorecard' : 'Scorecard'}
                    </Button>
                  </>
                )}
              </div>
              {group && (
                <ExperimentDataView
                  // The route does not remount between experiments; without this the next inherits this one's columns.
                  key={group.id}
                  group={group}
                  paretoVisible={paretoVisible}
                  trendVisible={trendVisible}
                  compareVisible={compareVisible}
                />
              )}
            </div>
          </>
        )}
      </Stack>
    </AccessibleTitle>
  );
};
