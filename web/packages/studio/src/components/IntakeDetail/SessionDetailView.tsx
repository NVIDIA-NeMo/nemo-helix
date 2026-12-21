// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { IconError } from '@nemo/icons/icons';
import { PageHeader, Stack, StatusMessage } from '@nvidia/foundations-react-core';
import { NoSpanSelected } from '@studio/components/IntakeDetail/NoSpanSelected';
import { SessionDeleteButton } from '@studio/components/IntakeDetail/SessionDeleteButton';
import { TraceDetailLayout } from '@studio/components/IntakeDetail/TraceDetailLayout';
import { TraceSpanTree } from '@studio/components/IntakeDetail/TraceDetailSpanTree';
import {
  SessionSummaryHeader,
  TraceSummaryHeader,
} from '@studio/components/IntakeDetail/TraceDetailSummaryHeader';
import { TraceDetailView } from '@studio/components/IntakeDetail/TraceDetailView';
import { TraceSpanAccordions } from '@studio/components/IntakeDetail/TraceSpanAccordions';
import {
  type TraceViewMode,
  TraceViewToolbar,
} from '@studio/components/IntakeDetail/TraceViewToolbar';
import { useSessionTrajectories } from '@studio/components/IntakeDetail/useSessionTrajectories';
import { Loading } from '@studio/components/Layouts/Loading';
import { NotFound } from '@studio/components/Layouts/NotFound';
import {
  type BreadcrumbsItemProps,
  useBreadcrumbs,
} from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { QUERY_PARAMETERS } from '@studio/routes/constants';
import {
  getAgentsListRoute,
  getIntakeSessionRoute,
  getIntakeTracesRoute,
} from '@studio/routes/utils';
import { getTraceDisplayName, type SessionTrajectory } from '@studio/util/intakeTelemetry';
import { type FC, type ReactNode, useCallback, useEffect, useMemo, useState } from 'react';
import { useSearchParams } from 'react-router';

export type SessionDetailRouteContext =
  | { readonly kind: 'intake' }
  | {
      readonly kind: 'agent';
      readonly parentBreadcrumbs: BreadcrumbsItemProps[];
      readonly getSessionHref: (sessionId: string) => string;
    }
  | {
      readonly kind: 'evaluation';
      readonly parentBreadcrumbs: BreadcrumbsItemProps[];
      readonly getSessionHref: (sessionId: string) => string;
      readonly headerActions?: ReactNode;
      readonly renderBody?: (body: {
        trajectories: readonly SessionTrajectory[];
        traceView: ReactNode;
      }) => ReactNode;
    };

interface SessionDetailViewProps {
  workspace: string;
  sessionId: string;
  routeContext?: SessionDetailRouteContext;
}

/** Session detail shell: session summary at the root, trace/span detail in URL-selected children. */
export const SessionDetailView: FC<SessionDetailViewProps> = ({
  workspace,
  sessionId,
  routeContext,
}) => {
  const [searchParams, setSearchParams] = useSearchParams();
  const traceId = searchParams.get(QUERY_PARAMETERS.traceId) || undefined;
  const linkedSpanId = searchParams.get(QUERY_PARAMETERS.spanId) || undefined;
  const [viewMode, setViewMode] = useState<TraceViewMode>('tree');
  const defaultGetSessionHref = useCallback(
    (targetSessionId: string) => getIntakeSessionRoute(workspace, targetSessionId),
    [workspace]
  );
  const getSessionHref =
    routeContext && routeContext.kind !== 'intake'
      ? routeContext.getSessionHref
      : defaultGetSessionHref;

  const {
    session,
    sessionError,
    isSessionLoading,
    tracesError,
    isTracesLoading,
    trajectories,
    explorer,
    testCaseName,
  } = useSessionTrajectories(workspace, sessionId);
  const sessionTitle =
    routeContext?.kind === 'evaluation' && testCaseName
      ? `Test case: ${testCaseName}`
      : `Session ${sessionId}`;
  const selectedTrajectory = trajectories.find(({ trace }) => trace.id === traceId);
  const title =
    traceId && routeContext?.kind !== 'evaluation'
      ? `Trace ${selectedTrajectory ? getTraceDisplayName(selectedTrajectory.trace) : traceId}`
      : sessionTitle;
  const sessionHref = getSessionHref(sessionId);
  // Traces live on their agent's page, so the way back needs the agent the session's traces carry.
  const agentName = trajectories.find(({ trace }) => trace.agent_name)?.trace.agent_name;
  const baseBreadcrumbs = useMemo(
    () =>
      routeContext && routeContext.kind !== 'intake'
        ? routeContext.parentBreadcrumbs
        : agentName
          ? [
              {
                slotLabel: 'Trace runs',
                href: getIntakeTracesRoute(workspace, { agentName }),
                preserveQuery: true,
              },
            ]
          : [{ slotLabel: 'Agents', href: getAgentsListRoute(workspace) }],
    [agentName, routeContext, workspace]
  );
  const traceParentBreadcrumbs = useMemo(
    () => [...baseBreadcrumbs, { slotLabel: sessionTitle, href: sessionHref }],
    [baseBreadcrumbs, sessionHref, sessionTitle]
  );
  const { setBreadcrumbs } = useBreadcrumbs();

  useEffect(() => {
    if (!traceId) {
      setBreadcrumbs([...baseBreadcrumbs, { slotLabel: sessionTitle }]);
    }
  }, [baseBreadcrumbs, setBreadcrumbs, sessionTitle, traceId]);

  useEffect(() => {
    if (traceId || !linkedSpanId) {
      return;
    }
    setSearchParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        next.delete(QUERY_PARAMETERS.spanId);
        return next;
      },
      { replace: true }
    );
  }, [linkedSpanId, setSearchParams, traceId]);

  const handleSelectSession = useCallback(() => {
    setSearchParams((previous) => {
      const next = new URLSearchParams(previous);
      next.delete(QUERY_PARAMETERS.traceId);
      next.delete(QUERY_PARAMETERS.spanId);
      return next;
    });
  }, [setSearchParams]);

  const handleSelectTrace = useCallback(
    (targetTraceId: string) => {
      setSearchParams((previous) => {
        const next = new URLSearchParams(previous);
        next.set(QUERY_PARAMETERS.traceId, targetTraceId);
        next.delete(QUERY_PARAMETERS.spanId);
        return next;
      });
    },
    [setSearchParams]
  );

  const handleSelectSidebarSpan = useCallback(
    (spanId: string, targetTraceId: string) => {
      setSearchParams((previous) => {
        const next = new URLSearchParams(previous);
        next.set(QUERY_PARAMETERS.traceId, targetTraceId);
        next.set(QUERY_PARAMETERS.spanId, spanId);
        return next;
      });
    },
    [setSearchParams]
  );

  if (sessionError?.response?.status === 404) {
    return (
      <Stack padding="density-2xl" gap="density-lg">
        <NotFound
          subheader="Session Not Found"
          message={
            routeContext?.kind === 'agent'
              ? 'No traces found for this session. Traces appear once the agent answers a message and its telemetry reaches Intake. The session may also have been deleted, or you may not have permission to view it.'
              : 'The session does not exist or you do not have permission to view it.'
          }
        />
      </Stack>
    );
  }

  if (isSessionLoading || isTracesLoading) {
    return <Loading description="Loading session..." />;
  }

  const error = sessionError ?? tracesError;
  if (error) {
    return (
      <StatusMessage
        className="mx-auto mt-density-2xl"
        size="medium"
        slotMedia={<IconError width={65} height={65} />}
        slotHeading="Error loading session"
        slotSubheading={error.message}
      />
    );
  }

  if (!session) {
    return null;
  }

  const traceView = (
    <Stack gap="density-2xl" className="min-w-0">
      {!traceId ? (
        <div data-testid="session-summary-header" className="w-full min-w-0">
          <SessionSummaryHeader session={session} />
        </div>
      ) : null}
      {traceId ? (
        <TraceDetailView
          workspace={workspace}
          traceId={traceId}
          sessionId={sessionId}
          parentBreadcrumbs={traceParentBreadcrumbs}
          traceSummary={selectedTrajectory?.trace}
          traceSummaryStatus={
            explorer.spansLoaded ? 'resolved' : explorer.spansError ? 'error' : 'loading'
          }
          traceSummaryErrorMessage={explorer.spansError?.message}
        >
          {(trace) => (
            <>
              <div data-testid="session-summary-header" className="w-full min-w-0">
                <TraceSummaryHeader trace={trace} />
              </div>
              <TraceSpanAccordions
                workspace={workspace}
                trace={trace}
                explorer={explorer}
                onSelectSession={handleSelectSession}
                onSelectTrace={handleSelectTrace}
                sessionDurationMs={session.duration_ms}
                sessionErrored={session.status === 'error'}
                viewMode={viewMode}
                onViewModeChange={setViewMode}
              />
            </>
          )}
        </TraceDetailView>
      ) : (
        <Stack gap="density-lg" className="min-w-0">
          <TraceViewToolbar
            viewMode={viewMode === 'graph' ? 'tree' : viewMode}
            onViewModeChange={setViewMode}
            showGraph={false}
          />
          <TraceDetailLayout
            navigation={
              <TraceSpanTree
                trajectories={trajectories}
                sessionDurationMs={session.duration_ms}
                sessionErrored={session.status === 'error'}
                sessionActive
                activeSpanId={null}
                onSelectSpan={handleSelectSidebarSpan}
                onSelectTrace={handleSelectTrace}
                onSelectSession={handleSelectSession}
              />
            }
          >
            <NoSpanSelected />
          </TraceDetailLayout>
        </Stack>
      )}
    </Stack>
  );

  return (
    <AccessibleTitle title={title}>
      <Stack gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0"
          slotHeading={title}
          slotActions={
            <Stack direction="row" gap="density-sm">
              {routeContext?.kind === 'evaluation' ? routeContext.headerActions : null}
              {routeContext?.kind !== 'evaluation' && (
                <SessionDeleteButton
                  key={[workspace, sessionId].join('/')}
                  workspace={workspace}
                  sessionId={sessionId}
                  agentName={agentName}
                />
              )}
            </Stack>
          }
        />
        {routeContext?.kind === 'evaluation' && routeContext.renderBody
          ? routeContext.renderBody({ trajectories, traceView })
          : traceView}
      </Stack>
    </AccessibleTitle>
  );
};
