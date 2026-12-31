// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ROUTES } from '@studio/constants/routes';
import { AgentDetailRoute } from '@studio/routes/agents/AgentDetailRoute';
import { AGENT_DETAIL_PAGES } from '@studio/routes/agents/AgentDetailRoute/tabs';
import type { RouteObject } from 'react-router';

export const agentDetailRoutes: RouteObject[] = [
  { path: ROUTES.workspace.agentDetail, element: <AgentDetailRoute /> },
  ...AGENT_DETAIL_PAGES.map(({ path, ...page }) => ({
    path,
    element: <AgentDetailRoute {...page} />,
  })),
];
