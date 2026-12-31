// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Task, Taskset, TasksetInput } from '@nemo/sdk/generated/evals/schema';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { server } from '@studio/mocks/node';
import { TasksetFormModal } from '@studio/routes/evaluation/tasksets/TasksetFormModal';
import { renderRoute } from '@studio/tests/util/render';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { delay, http, HttpResponse } from 'msw';

const TASKSET_URL = `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/:workspace/tasksets/:name`;

const TASKS_URL = `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/:workspace/tasks`;

const taskName = (i: number) => `task-${String(i).padStart(3, '0')}`;

const mockManyTasks = (total: number, toName = taskName) => {
  const requests: { page: number; search: string | null }[] = [];
  const all = Array.from({ length: total }, (_, i) => ({
    id: toName(i),
    name: toName(i),
    workspace: 'default',
  })) as Task[];
  server.use(
    http.get(TASKS_URL, ({ request }) => {
      const params = new URL(request.url).searchParams;
      const page = Number(params.get('page'));
      const pageSize = Number(params.get('page_size'));
      const search = params.get('filter[name][$like]');
      requests.push({ page, search });
      const like = new RegExp((search ?? '').replaceAll('_', '.'));
      const rows = all.filter(({ name }) => like.test(name));
      return HttpResponse.json({
        data: rows.slice((page - 1) * pageSize, page * pageSize),
        pagination: {
          page,
          page_size: pageSize,
          total_pages: Math.ceil(rows.length / pageSize),
          total_results: rows.length,
        },
      });
    })
  );
  return requests;
};

const renderModal = (onClose = vi.fn(), taskset?: Taskset) => {
  renderRoute(undefined, {
    history: '/workspaces/default/evaluation/tasksets',
    routes: [
      {
        path: ROUTES.workspace.tasksets,
        element: <TasksetFormModal open onClose={onClose} taskset={taskset} />,
      },
      { path: ROUTES.workspace.tasksetDetail, element: <div>detail page</div> },
    ],
  });
  return { onClose };
};

const selectTask = async (name: string) => {
  await userEvent.click(screen.getByRole('combobox', { name: 'Tasks' }));
  await userEvent.click(await screen.findByRole('option', { name }));
  await userEvent.keyboard('{Escape}');
};

describe('TasksetFormModal', () => {
  it('creates the taskset from the selected tasks and opens it', async () => {
    let request: { name: unknown; body: TasksetInput } | undefined;
    server.use(
      http.post(TASKSET_URL, async ({ request: req, params }) => {
        request = { name: params.name, body: (await req.json()) as TasksetInput };
        return HttpResponse.json({}, { status: 201 });
      })
    );
    const { onClose } = renderModal();

    await userEvent.type(screen.getByRole('textbox', { name: 'Name' }), 'My Suite');
    await userEvent.type(
      screen.getByRole('textbox', { name: 'Description (optional)' }),
      'Sorting smoke tests'
    );
    await selectTask('sort-ints');
    await selectTask('sort-strings');
    await userEvent.click(screen.getByRole('button', { name: 'Create' }));

    expect(await screen.findByText('detail page')).toBeInTheDocument();
    expect(request).toEqual({
      name: 'my-suite',
      body: { tasks: ['sort-ints', 'sort-strings'], description: 'Sorting smoke tests' },
    });
    expect(onClose).toHaveBeenCalled();
  });

  it('requires a name and at least one task', async () => {
    renderModal();
    await userEvent.click(screen.getByRole('button', { name: 'Create' }));
    expect(await screen.findByText('Select at least one task.')).toBeInTheDocument();
    expect(
      screen.getByText('Name must start with a letter and be at least 2 characters.')
    ).toBeInTheDocument();
  });

  it('keeps the modal open and shows the server error when the name is taken', async () => {
    const { onClose } = renderModal();
    await userEvent.type(screen.getByRole('textbox', { name: 'Name' }), 'sort-suite');
    await selectTask('sort-ints');
    await userEvent.click(screen.getByRole('button', { name: 'Create' }));

    expect(await screen.findByText(/already exists/)).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('shows the loading row in the task picker while tasks load', async () => {
    server.use(
      http.get(`${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/:workspace/tasks`, async () => {
        await delay('infinite');
        return HttpResponse.json({});
      })
    );
    renderModal();

    await userEvent.click(screen.getByRole('combobox', { name: 'Tasks' }));

    expect(await screen.findByRole('listbox')).toHaveAttribute('aria-busy', 'true');
    expect(screen.getAllByText('Loading tasks…')).not.toHaveLength(0);
  });

  it('shows the reason and offers a retry when the tasks fail to load', async () => {
    server.use(
      http.get(
        `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/:workspace/tasks`,
        () => HttpResponse.json({ detail: 'boom' }, { status: 500 }),
        { once: true }
      )
    );
    renderModal();
    expect(await screen.findByText(/Couldn.t load tasks: boom/)).toBeInTheDocument();
    await userEvent.click(await screen.findByRole('button', { name: 'Retry' }));
    await selectTask('sort-ints');
    expect(screen.queryByText(/Couldn.t load tasks/)).not.toBeInTheDocument();
  });

  it('searches tasks on the server and keeps earlier selections', async () => {
    const requests = mockManyTasks(120);
    renderModal();
    const input = screen.getByRole('combobox', { name: 'Tasks' });

    await selectTask(taskName(0));
    await userEvent.type(input, '119');
    await userEvent.click(await screen.findByRole('option', { name: taskName(119) }));

    expect(requests).toContainEqual({ page: 1, search: '119' });
    expect(requests.every(({ page }) => page === 1)).toBe(true);
    expect(screen.getByRole('button', { name: `Remove ${taskName(0)}` })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: `Remove ${taskName(119)}` })).toBeInTheDocument();
  });

  it('hides selected tasks that do not match the search', async () => {
    mockManyTasks(120);
    renderModal();
    await selectTask(taskName(0));
    await userEvent.type(screen.getByRole('combobox', { name: 'Tasks' }), '119');

    expect(await screen.findByRole('option', { name: taskName(119) })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: taskName(0) })).not.toBeInTheDocument();
  });

  it('loads the next page when the list is scrolled to the bottom', async () => {
    const requests = mockManyTasks(120);
    renderModal();
    await userEvent.click(screen.getByRole('combobox', { name: 'Tasks' }));
    await screen.findByRole('option', { name: taskName(49) });
    expect(screen.queryByRole('option', { name: taskName(50) })).not.toBeInTheDocument();

    fireEvent.scroll(screen.getByRole('listbox'));

    expect(await screen.findByRole('option', { name: taskName(50) })).toBeInTheDocument();
    expect(requests.map(({ page }) => page)).toEqual([1, 2]);
  });

  it('skips pages that hold only current members when loading more', async () => {
    const requests = mockManyTasks(170);
    renderModal(vi.fn(), {
      name: 'big',
      workspace: 'default',
      tasks: Array.from({ length: 100 }, (_, i) => `default/${taskName(i)}#sha`),
    } as Taskset);
    await userEvent.click(screen.getByRole('combobox', { name: 'Tasks' }));
    const listbox = await screen.findByRole('listbox');
    await waitFor(() => expect(listbox).not.toHaveAttribute('aria-busy', 'true'));

    fireEvent.scroll(listbox);

    expect(await screen.findByRole('option', { name: taskName(100) })).toBeInTheDocument();
    expect(requests.map(({ page }) => page)).toEqual([1, 2, 3]);
  });

  it('lists every server match when the search contains an underscore', async () => {
    mockManyTasks(60, (i) => (i < 55 ? `a-b-${i}` : `a_b_${i}`));
    renderModal();
    await userEvent.type(screen.getByRole('combobox', { name: 'Tasks' }), 'a_b');
    const listbox = await screen.findByRole('listbox');
    await waitFor(() => expect(listbox).not.toHaveAttribute('aria-busy', 'true'));
    expect(screen.getByRole('option', { name: 'a-b-0' })).toBeInTheDocument();

    fireEvent.scroll(listbox);

    expect(await screen.findByRole('option', { name: 'a_b_59' })).toBeInTheDocument();
  });
});
