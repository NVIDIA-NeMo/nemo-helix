// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type SessionDetailRouteContext,
  SessionDetailView,
} from '@studio/components/IntakeDetail/SessionDetailView';
import { NotFound } from '@studio/components/Layouts/NotFound';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import {
  getAgentDetailRoute,
  getAgentSessionRoute,
  getAgentSessionsTabRoute,
  getAgentsListRoute,
} from '@studio/routes/utils';
import { type FC, useMemo } from 'react';
import { useParams } from 'react-router';

type AgentSessionRouteParams = Record<
  typeof ROUTE_PARAMS.agentName | typeof ROUTE_PARAMS.sessionId,
  string | undefined
>;

export const AgentSessionDetailRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const { [ROUTE_PARAMS.agentName]: agentName = '', [ROUTE_PARAMS.sessionId]: sessionId } =
    useParams<AgentSessionRouteParams>();
  const routeContext = useMemo<SessionDetailRouteContext>(
    () => ({
      kind: 'agent',
      parentBreadcrumbs: [
        { slotLabel: 'Agents', href: getAgentsListRoute(workspace) },
        { slotLabel: agentName, href: getAgentDetailRoute(workspace, agentName) },
        {
          slotLabel: 'Sessions',
          href: getAgentSessionsTabRoute(workspace, agentName),
          preserveQuery: true,
        },
      ],
      getSessionHref: (id) => getAgentSessionRoute(workspace, agentName, id),
    }),
    [agentName, workspace]
  );

  if (!sessionId) {
    return <NotFound subheader="Session Not Found" message="The route is missing a session ID." />;
  }
  return (
    <SessionDetailView workspace={workspace} sessionId={sessionId} routeContext={routeContext} />
  );
};
