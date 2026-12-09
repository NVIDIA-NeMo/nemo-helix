// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { CreateSessionRequest } from '@nemo/sdk/generated/agents/schema/CreateSessionRequest';
import { SessionStatus } from '@nemo/sdk/generated/agents/schema/SessionStatus';
import {
  AGENT_SESSION_CLOSE_URL,
  AGENT_SESSIONS_URL,
  agentSessionFixture,
} from '@studio/mocks/handlers/agentSessions';
import { server } from '@studio/mocks/node';
import { http, HttpResponse } from 'msw';

type CreateFailure = number | 'network';

interface MockAgentSessionsOptions {
  /** Failures for the first create attempts, in order; later attempts succeed. */
  failCreateWith?: CreateFailure[];
  /** Create responses wait for this before answering. */
  createGate?: Promise<void>;
}

export interface AgentSessionRequests {
  attempts: string[];
  created: string[];
  closed: string[];
}

/** Records session create/close calls; created sessions are keyed `1`, `2`, ... in order. */
export const mockAgentSessions = ({
  failCreateWith = [],
  createGate,
}: MockAgentSessionsOptions = {}): AgentSessionRequests => {
  const requests: AgentSessionRequests = { attempts: [], created: [], closed: [] };

  server.use(
    http.post(AGENT_SESSIONS_URL, async ({ request, params }) => {
      const { deployment_id } = (await request.json()) as CreateSessionRequest;
      const failure = failCreateWith[requests.attempts.length];
      requests.attempts.push(deployment_id);
      await createGate;
      if (failure === 'network') {
        return HttpResponse.error();
      }
      if (failure) {
        return HttpResponse.json({ detail: 'Session create failed.' }, { status: failure });
      }
      requests.created.push(deployment_id);
      return HttpResponse.json(
        agentSessionFixture(
          String(requests.created.length),
          deployment_id,
          String(params.workspace)
        ),
        { status: 201 }
      );
    }),
    http.post(AGENT_SESSION_CLOSE_URL, ({ params }) => {
      requests.closed.push(String(params.name));
      return HttpResponse.json({ name: params.name, status: SessionStatus.closed });
    })
  );

  return requests;
};
