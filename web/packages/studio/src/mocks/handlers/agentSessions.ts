// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getAgentsListSessionsQueryKey } from '@nemo/sdk/generated/agents/agent-sessions';
import type { AgentSession } from '@nemo/sdk/generated/agents/schema/AgentSession';
import type { CreateSessionRequest } from '@nemo/sdk/generated/agents/schema/CreateSessionRequest';
import { SessionStatus } from '@nemo/sdk/generated/agents/schema/SessionStatus';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { http, HttpResponse } from 'msw';

export const AGENT_SESSIONS_URL = mockApiUrl(getAgentsListSessionsQueryKey, ':workspace');
export const AGENT_SESSION_CLOSE_URL = `${AGENT_SESSIONS_URL}/:name/close`;

export const agentSessionFixture = (
  key: string,
  deploymentId: string,
  workspace = 'default'
): AgentSession => ({
  id: `agent-session-${key}`,
  entity_id: `agent-session-${key}`,
  name: `session-${key}`,
  session_uuid: `uuid-${key}`,
  workspace,
  deployment_id: deploymentId,
  status: SessionStatus.active,
  created_at: '2026-01-01T00:00:00Z',
  created_by: 'studio-user',
  updated_at: '2026-01-01T00:00:00Z',
  updated_by: 'studio-user',
  parent: '',
  db_version: 1,
});

let sessionCount = 0;

export const agentSessionsHandlers = [
  http.post(AGENT_SESSIONS_URL, async ({ request, params }) => {
    const { deployment_id } = (await request.json()) as CreateSessionRequest;
    sessionCount += 1;
    return HttpResponse.json(
      agentSessionFixture(String(sessionCount), deployment_id, String(params.workspace)),
      { status: 201 }
    );
  }),
  http.post(AGENT_SESSION_CLOSE_URL, ({ params }) =>
    HttpResponse.json({ name: params.name, status: SessionStatus.closed })
  ),
];
