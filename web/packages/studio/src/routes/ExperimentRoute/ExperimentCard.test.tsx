// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import type { ExperimentResponse } from '@nemo/sdk/generated/platform/schema';
import { ExperimentCard } from '@studio/routes/ExperimentRoute/ExperimentCard';
import { render, screen } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';

it.each([false, true])('offers deletion on experiment cards (favorite: %s)', async (isFavorite) => {
  const group: ExperimentResponse = {
    id: 'experiment',
    name: 'sample',
    workspace: DEFAULT_WORKSPACE,
    is_favorite: isFavorite,
    default_sort: '-created_at',
  };
  render(<ExperimentCard group={group} workspace={DEFAULT_WORKSPACE} />);
  expect(screen.getByRole('link', { name: 'sample' })).toBeVisible();
  expect(
    screen.queryByRole('button', { name: 'Delete experiment sample' })
  ).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'More actions for experiment sample' }));
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  await userEvent.click(await screen.findByRole('menuitem', { name: 'Delete' }));
  expect(await screen.findByRole('dialog')).toBeVisible();
  expect(
    screen.getByText(/Evaluations belonging only to the selected experiments will also be deleted/)
  ).toBeVisible();
});

it.each([
  ['model', 'Model'],
  ['agent', 'Agent'],
] as const)('labels a %s experiment on its card', async (type, label) => {
  const group: ExperimentResponse = {
    id: 'experiment',
    name: 'typed',
    workspace: DEFAULT_WORKSPACE,
    default_sort: '-created_at',
    type,
  };
  render(<ExperimentCard group={group} workspace={DEFAULT_WORKSPACE} />);
  expect(await screen.findByText(label)).toBeVisible();
});

it('shows no type label on an untyped experiment', async () => {
  const group: ExperimentResponse = {
    id: 'experiment',
    name: 'untyped',
    workspace: DEFAULT_WORKSPACE,
    default_sort: '-created_at',
  };
  render(<ExperimentCard group={group} workspace={DEFAULT_WORKSPACE} />);
  expect(await screen.findByRole('link', { name: 'untyped' })).toBeVisible();
  expect(screen.queryByText('Model')).not.toBeInTheDocument();
  expect(screen.queryByText('Agent')).not.toBeInTheDocument();
});
