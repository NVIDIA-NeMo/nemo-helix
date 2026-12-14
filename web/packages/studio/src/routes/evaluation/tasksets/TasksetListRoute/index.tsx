// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { Button, Flex, PageHeader, Stack } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { FeatureFlagBadge } from '@studio/components/FeatureFlagBadge';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { TasksetActionModals } from '@studio/routes/evaluation/tasksets/TasksetActions/TasksetActionModals';
import { TasksetFormModal } from '@studio/routes/evaluation/tasksets/TasksetFormModal';
import { TasksetsDataView } from '@studio/routes/evaluation/tasksets/TasksetListRoute/TasksetsDataView';
import type { TasksetActionRequest } from '@studio/routes/evaluation/tasksets/types';
import { getTasksetsRoute } from '@studio/routes/utils';
import { type FC, useState } from 'react';

export const TasksetListRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const [isCreateOpen, setIsCreateOpen] = useState(false);
  const [actionRequest, setActionRequest] = useState<TasksetActionRequest>();
  // A request made in another workspace must not apply here (e.g. after browser Back).
  const request = actionRequest?.taskset.workspace === workspace ? actionRequest : undefined;
  useBreadcrumbs({ items: [{ href: getTasksetsRoute(workspace), slotLabel: 'Tasksets' }] });

  usePageCommands([
    {
      id: 'create',
      title: 'Create taskset',
      keywords: ['new', 'create', 'add', 'tasks'],
      shortcut: CREATE_SHORTCUT,
      perform: () => setIsCreateOpen(true),
    },
  ]);

  return (
    <AccessibleTitle title="Tasksets">
      <Stack className="h-full" gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0"
          slotHeading={
            <Flex align="center" gap="density-md">
              Tasksets
              <FeatureFlagBadge flag="tasksetsEnabled" />
            </Flex>
          }
          slotActions={
            <Button color="brand" onClick={() => setIsCreateOpen(true)}>
              Create Taskset
            </Button>
          }
          slotDescription="A taskset is a versioned group of stored tasks that an agent evaluation runs against. Each change publishes a new revision, and tags such as latest point at one."
        />
        <TasksetsDataView
          workspace={workspace}
          onCreate={() => setIsCreateOpen(true)}
          onRequestAction={setActionRequest}
        />
      </Stack>
      <TasksetFormModal open={isCreateOpen} onClose={() => setIsCreateOpen(false)} />
      <TasksetActionModals
        request={request}
        // A late close from an older modal (e.g. a delete settling) must not clear a newer request.
        onClose={() => setActionRequest((current) => (current === request ? undefined : current))}
      />
    </AccessibleTitle>
  );
};
