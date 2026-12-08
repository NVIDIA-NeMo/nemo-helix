// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { EVALS_ENABLED, TASKSETS_ENABLED } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import {
  gateEvaluationBenchmarksRoutes,
  gateEvaluationRoutes,
  gateModelEvaluationFormRoutes,
  gateTasksetRoutes,
  getEvaluationResultsRoute,
  getTasksetsRoute,
  getTasksRoute,
} from '@studio/routes/utils';
import { Navigate, type RouteObject } from 'react-router';

const EvaluationLayout = lazyRoute(() =>
  import('@studio/routes/evaluation/EvaluationLayout').then((module) => ({
    default: module.EvaluationLayout,
  }))
);
const EvaluationResultsLayout = lazyRoute(() =>
  import('@studio/routes/evaluation/EvaluationResultsLayout').then((module) => ({
    default: module.EvaluationResultsLayout,
  }))
);
const EvaluationResultsRoute = lazyRoute(() =>
  import('@studio/routes/evaluation/EvaluationResultsRoute').then((module) => ({
    default: module.EvaluationResultsRoute,
  }))
);
const EvaluationResultDetailsRoute = lazyRoute(() =>
  import('@studio/routes/evaluation/EvaluationResultDetailsRoute').then((module) => ({
    default: module.EvaluationResultDetailsRoute,
  }))
);
const EvaluationNewRoute = lazyRoute(() =>
  import('@studio/routes/evaluation/EvaluationNewRoute').then((module) => ({
    default: module.EvaluationNewRoute,
  }))
);

const TaskListRoute = lazyRoute(() =>
  import('@studio/routes/evaluation/tasks/TaskListRoute').then((module) => ({
    default: module.TaskListRoute,
  }))
);
const TaskDetailRoute = lazyRoute(() =>
  import('@studio/routes/evaluation/tasks/TaskDetailRoute').then((module) => ({
    default: module.TaskDetailRoute,
  }))
);
const TasksetListRoute = lazyRoute(() =>
  import('@studio/routes/evaluation/tasksets/TasksetListRoute').then((module) => ({
    default: module.TasksetListRoute,
  }))
);
const TasksetDetailRoute = lazyRoute(() =>
  import('@studio/routes/evaluation/tasksets/TasksetDetailRoute').then((module) => ({
    default: module.TasksetDetailRoute,
  }))
);

export const evaluationRoutes: RouteObject[] = gateEvaluationRoutes([
  {
    path: ROUTES.workspace.evaluation,
    element: <EvaluationLayout />,
    errorElement: <RouteErrorPanel title="Evaluator" />,
    children: [
      {
        index: true,
        element: <Navigate to="results" replace />,
      },
      ...gateEvaluationBenchmarksRoutes([]),
    ],
  },
  ...gateModelEvaluationFormRoutes({
    path: ROUTES.workspace.evaluationNew,
    element: <EvaluationNewRoute />,
    errorElement: <RouteErrorPanel title="Evaluator" />,
  }),
  {
    path: ROUTES.workspace.evaluationResultDetails,
    element: <EvaluationResultDetailsRoute />,
    errorElement: <RouteErrorPanel title="Evaluator" />,
  },
  {
    path: ROUTES.workspace.evaluationResults,
    element: <EvaluationResultsLayout />,
    errorElement: <RouteErrorPanel title="Evaluator" />,
    children: [
      {
        index: true,
        element: <EvaluationResultsRoute />,
      },
    ],
  },
  ...gateTasksetRoutes([
    {
      path: ROUTES.workspace.tasksets,
      element: <TasksetListRoute />,
      errorElement: <RouteErrorPanel title="Tasksets" />,
    },
    ...[ROUTES.workspace.tasksetDetail, ROUTES.workspace.tasksetDetailTab].map((path) => ({
      path,
      element: <TasksetDetailRoute />,
      errorElement: <RouteErrorPanel title="Taskset" />,
    })),
    {
      path: ROUTES.workspace.tasks,
      element: <TaskListRoute />,
      errorElement: <RouteErrorPanel title="Tasks" />,
    },
    ...[ROUTES.workspace.taskDetail, ROUTES.workspace.taskDetailTab].map((path) => ({
      path,
      element: <TaskDetailRoute />,
      errorElement: <RouteErrorPanel title="Task" />,
    })),
  ]),
]);

// The results page renders inside its layout, so both chunks are needed before it can show.
const preloadEvaluationResultsPage = async () => {
  await Promise.all([EvaluationResultsLayout.preload(), EvaluationResultsRoute.preload()]);
};

const NavIcon = ENTITY_ICONS.evaluationResults;
const TasksetsIcon = ENTITY_ICONS.tasksets;
const TasksIcon = ENTITY_ICONS.tasks;

export const getEvaluationSideNavItems = (workspace: string) =>
  EVALS_ENABLED
    ? [
        {
          id: 'evaluation-results',
          slotIcon: <NavIcon className={iconColorClass} />,
          slotLabel: 'Model Evaluations',
          href: getEvaluationResultsRoute(workspace),
          prefetch: preloadEvaluationResultsPage,
        },
      ]
    : [];

/** Tasksets and the tasks they group sit in the Evaluations nav group, beside the Experiments they feed. */
export const getTasksetSideNavItems = (workspace: string) =>
  EVALS_ENABLED && TASKSETS_ENABLED
    ? [
        {
          id: 'tasksets',
          slotIcon: <TasksetsIcon className={iconColorClass} />,
          slotLabel: 'Tasksets',
          href: getTasksetsRoute(workspace),
          prefetch: TasksetListRoute.preload,
        },
        {
          id: 'tasks',
          slotIcon: <TasksIcon className={iconColorClass} />,
          slotLabel: 'Tasks',
          href: getTasksRoute(workspace),
          prefetch: TaskListRoute.preload,
        },
      ]
    : [];
