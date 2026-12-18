// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { ExpandableMessage } from '@nemo/common/src/components/ExpandableMessage';
import { KVPair } from '@nemo/common/src/components/KVPair';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import {
  getCompassGetInsightQueryKey,
  getCompassListInsightsQueryKey,
  useCompassGetInsight,
  useCompassUpdateInsight,
} from '@nemo/sdk/generated/compass/compass-insights';
import type { InsightStatus, UpdateInsightRequest } from '@nemo/sdk/generated/compass/schema';
import {
  Anchor,
  Button,
  Card,
  Divider,
  Flex,
  PageHeader,
  Stack,
  Tag,
  Text,
} from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { FeatureFlagBadge } from '@studio/components/FeatureFlagBadge';
import { Loading } from '@studio/components/Layouts/Loading';
import { LINK_DOCS_STUDIO_EVALUATION } from '@studio/constants/links';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { insightActions, insightStatusColor } from '@studio/routes/optimizer/insightStatus';
import { InsightTracesTable } from '@studio/routes/optimizer/InsightTracesTable';
import { InsightExperiments } from '@studio/routes/optimizer/OptimizerInsightRoute/InsightExperiments';
import { ResolutionEvaluation } from '@studio/routes/optimizer/OptimizerInsightRoute/ResolutionEvaluation';
import { ResolveInsightModal } from '@studio/routes/optimizer/OptimizerInsightRoute/ResolveInsightModal';
import { getOptimizerRoute } from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, useEffect, useState } from 'react';
import { useParams } from 'react-router';

export const OptimizerInsightRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const { insightId = '' } = useParams<{ insightId: string }>();
  const queryClient = useQueryClient();
  const toast = useToast();
  const insightKey = `${workspace}/${insightId}`;
  const [resolving, setResolving] = useState<string>();

  const { data: insight, isLoading, isError, refetch } = useCompassGetInsight(workspace, insightId);

  const { mutate: updateInsight, isPending: isUpdating } = useCompassUpdateInsight({
    mutation: {
      onSuccess: (updated, { data }) => {
        const sentEvidence =
          data.resolved_by_evaluation !== undefined || data.resolution_note !== undefined;
        if (
          (sentEvidence && !('resolved_by_evaluation_id' in updated)) ||
          (data.resolved_by_evaluation !== undefined &&
            ((updated.resolved_by_evaluation ?? null) !== data.resolved_by_evaluation ||
              Boolean(updated.resolved_by_evaluation_id) !==
                Boolean(data.resolved_by_evaluation))) ||
          (data.resolution_note !== undefined &&
            (updated.resolution_note ?? null) !== data.resolution_note)
        ) {
          toast.error('The server did not save the resolution evidence. Your input is still here.');
          return;
        }
        setResolving((current) => (current === insightKey ? undefined : current));
        queryClient.invalidateQueries({
          queryKey: getCompassGetInsightQueryKey(workspace, insightId),
        });
        queryClient.invalidateQueries({
          queryKey: getCompassListInsightsQueryKey(workspace),
        });
      },
      onError: (error, { data }) =>
        toast.error(
          data.resolved_by_evaluation !== undefined || data.resolution_note !== undefined
            ? getErrorMessage(error)
            : 'Failed to update insight.'
        ),
    },
  });

  const handleAction = (target: InsightStatus) => {
    if (target === 'resolved') {
      setResolving(insightKey);
    } else {
      updateInsight({ workspace, insightId, data: { status: target } });
    }
  };

  // The Insights link depends on the insight's agent: wait for the load so it never points at a stale target.
  const { setBreadcrumbs } = useBreadcrumbs();
  const agentName = insight?.agent;
  const title = insight?.title ?? insightId;
  useEffect(() => {
    if (isLoading) {
      return;
    }
    setBreadcrumbs([
      { href: getOptimizerRoute(workspace, { agentName }), slotLabel: 'Insights' },
      { slotLabel: title },
    ]);
    return () => setBreadcrumbs([]);
  }, [setBreadcrumbs, isLoading, workspace, agentName, title]);

  // Mirrors the header buttons, which only render for a loaded insight; Delete is left out.
  const shownStatus = insight && !isError ? (insight.status ?? 'open') : undefined;
  usePageCommands([
    {
      id: 'insight.edit-resolution',
      title: 'Edit resolution',
      keywords: ['note', 'evaluation'],
      enabled: shownStatus === 'resolved' && !isUpdating,
      perform: () => setResolving(insightKey),
    },
    {
      id: 'insight.resolve',
      title: 'Resolve insight',
      keywords: ['close', 'done', 'fixed'],
      enabled: shownStatus === 'open' && !isUpdating,
      perform: () => handleAction('resolved'),
    },
    {
      id: 'insight.reopen',
      title: 'Reopen insight',
      keywords: ['open', 'restore'],
      enabled: shownStatus !== undefined && shownStatus !== 'open' && !isUpdating,
      perform: () => handleAction('open'),
    },
  ]);

  if (isLoading && !insight) {
    return <Loading description="Loading insight..." />;
  }

  if (isError || !insight) {
    return (
      <AccessibleTitle title="Insight">
        <Stack className="h-full overflow-auto" gap="density-2xl" padding="density-2xl">
          <ErrorMessage
            header="Failed to load insight"
            message="The insight could not be loaded. It may have been deleted or you may not have access."
            slotFooter={
              <Flex gap="density-sm">
                <Button type="button" kind="tertiary" onClick={() => refetch()}>
                  Retry
                </Button>
                <Link to={getOptimizerRoute(workspace, { agentName })}>
                  <Button kind="secondary">Back to Optimizer</Button>
                </Link>
              </Flex>
            }
          />
        </Stack>
      </AccessibleTitle>
    );
  }

  const traceRefs = (insight.evidence ?? []).map((item) => item.trace_id);
  const status = insight.status ?? 'open';
  const editingResolution = status === 'resolved';

  const saveResolution = (name?: string, note?: string) => {
    const data: UpdateInsightRequest = {};
    if (!editingResolution) {
      data.status = 'resolved';
    }
    // Omit the unchanged name so a note edit cannot rebind a recreated evaluation.
    if (name !== (insight.resolved_by_evaluation ?? undefined)) {
      data.resolved_by_evaluation = name ?? null;
    }
    if (note !== (insight.resolution_note ?? undefined)) {
      data.resolution_note = note ?? null;
    }
    if (Object.keys(data).length === 0) {
      setResolving(undefined);
      return;
    }
    updateInsight({ workspace, insightId, data });
  };

  return (
    <AccessibleTitle title={`Insight - ${insight.title}`}>
      <Stack className="h-full overflow-auto" gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0"
          slotHeading={
            <Flex className="items-center gap-density-md">
              {insight.title}
              <FeatureFlagBadge flag="optimizerEnabled" />
            </Flex>
          }
          slotDescription={
            <>
              Insight generated from observed sessions by Compass.{' '}
              <Anchor href={LINK_DOCS_STUDIO_EVALUATION} target="_blank">
                Learn more
              </Anchor>
            </>
          }
          slotActions={
            <Flex gap="density-sm">
              {editingResolution && (
                <Button
                  kind="secondary"
                  disabled={isUpdating}
                  onClick={() => setResolving(insightKey)}
                >
                  Edit resolution
                </Button>
              )}
              {insightActions(status).map((action) => (
                <Button
                  key={action.target}
                  kind={action.kind}
                  color={action.color}
                  disabled={isUpdating}
                  onClick={() => handleAction(action.target)}
                >
                  {action.label}
                </Button>
              ))}
            </Flex>
          }
        />

        <div className="flex gap-8">
          <KVPair
            label="Status"
            orientation="vertical"
            value={
              <Tag kind="outline" color={insightStatusColor(status)} readOnly>
                {status}
              </Tag>
            }
          />
          <Divider orientation="vertical" className="grow-0 self-stretch" />
          <KVPair label="Agent" orientation="vertical" value={insight.agent || '—'} />
          <Divider orientation="vertical" className="grow-0 self-stretch" />
          <KVPair
            label="Created"
            orientation="vertical"
            value={insight.created_at ? <RelativeTime datetime={insight.created_at} /> : '—'}
          />
          <Divider orientation="vertical" className="grow-0 self-stretch" />
          <KVPair
            label="Updated"
            orientation="vertical"
            value={insight.updated_at ? <RelativeTime datetime={insight.updated_at} /> : '—'}
          />
        </div>

        {resolving === insightKey && status !== 'deleted' && (
          <ResolveInsightModal
            pending={isUpdating}
            editing={editingResolution}
            initialName={insight.resolved_by_evaluation}
            initialNote={insight.resolution_note}
            onClose={() => setResolving(undefined)}
            onResolve={saveResolution}
          />
        )}

        {status === 'resolved' && (insight.resolved_by_evaluation || insight.resolution_note) && (
          <Card>
            <Stack gap="density-sm">
              <Text kind="label/bold/md">Resolution</Text>
              {insight.resolved_by_evaluation && (
                <KVPair
                  label="Resolving evaluation"
                  value={
                    <ResolutionEvaluation
                      workspace={workspace}
                      name={insight.resolved_by_evaluation}
                      id={insight.resolved_by_evaluation_id}
                    />
                  }
                />
              )}
              {insight.resolution_note && (
                <KVPair label="Resolution note" value={insight.resolution_note} />
              )}
            </Stack>
          </Card>
        )}

        <div className="flex items-stretch gap-density-lg">
          <Card className="w-1/2">
            <Stack className="h-full gap-density-sm">
              <Text kind="label/bold/md">Description</Text>
              {insight.description ? (
                <ExpandableMessage
                  message={insight.description}
                  attributes={{ Text: { kind: 'body/regular/md' } }}
                />
              ) : (
                <Text kind="body/regular/md">—</Text>
              )}
            </Stack>
          </Card>

          <Card className="w-1/2 min-w-0">
            <InsightExperiments workspace={workspace} insightId={insightId} />
          </Card>
        </div>

        <Stack className="gap-density-sm">
          <Text kind="label/bold/md">Observed Sessions ({traceRefs.length})</Text>
          <InsightTracesTable workspace={workspace} traceIds={traceRefs} />
        </Stack>
      </Stack>
    </AccessibleTitle>
  );
};
