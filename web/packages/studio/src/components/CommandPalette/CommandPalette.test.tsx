// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  COMMAND_PALETTE_LABEL,
  COMMAND_PALETTE_SEARCH_LABEL,
  CommandPalette,
  type CommandPaletteProps,
} from '@studio/components/CommandPalette/CommandPalette';
import type { CommandGroup, CommandItem } from '@studio/components/CommandPalette/types';
import { render, screen, waitFor, within } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';

const JOBS: CommandItem = { id: 'page:jobs', label: 'Jobs', group: 'Pages', href: '/w/jobs' };
const DATASETS: CommandItem = {
  id: 'page:dataset-list',
  label: 'Datasets',
  group: 'Pages',
  href: '/w/datasets',
};
const CREATE_DATASET: CommandItem = {
  id: 'action:create-dataset',
  label: 'Create Dataset',
  group: 'Actions',
  onSelect: () => {},
};
const GROUPS: CommandGroup[] = [
  { heading: 'Pages', items: [JOBS, DATASETS] },
  { heading: 'Actions', items: [CREATE_DATASET] },
];

type HarnessProps = Omit<CommandPaletteProps, 'open' | 'query' | 'onQueryChange'>;

/** Owns the query like the provider does; `groups` stay fixed so tests control the results. */
const Harness = (props: HarnessProps) => {
  const [query, setQuery] = useState('');
  return <CommandPalette open query={query} onQueryChange={setQuery} {...props} />;
};

const renderPalette = (props: Partial<HarnessProps> = {}) => {
  const onOpenChange = vi.fn();
  const onActivate = vi.fn();
  render(
    <Harness groups={GROUPS} onOpenChange={onOpenChange} onActivate={onActivate} {...props} />
  );
  return {
    user: userEvent.setup(),
    onOpenChange,
    onActivate,
    input: screen.getByRole('combobox', { name: COMMAND_PALETTE_SEARCH_LABEL }),
  };
};

const option = (name: string) => screen.getByRole('option', { name });

describe('CommandPalette', () => {
  it('is a named dialog whose focused search field controls the results listbox', async () => {
    const { input } = renderPalette();

    expect(screen.getByRole('dialog', { name: COMMAND_PALETTE_LABEL })).toBeInTheDocument();
    expect(input).toHaveAttribute('aria-expanded', 'true');
    expect(input).toHaveAttribute(
      'aria-controls',
      screen.getByRole('listbox', { name: 'Results' }).id
    );
    await waitFor(() => expect(input).toHaveFocus());
  });

  it('lists results under labelled groups', () => {
    renderPalette();

    const pages = screen.getByRole('group', { name: 'Pages' });
    expect(
      within(pages)
        .getAllByRole('option')
        .map((node) => node.textContent)
    ).toEqual(['Jobs', 'Datasets']);
    expect(
      within(screen.getByRole('group', { name: 'Actions' })).getByRole('option', {
        name: 'Create Dataset',
      })
    ).toBeInTheDocument();
  });

  it('starts on the first result and moves with the arrow keys, wrapping at both ends', async () => {
    const { user, input } = renderPalette();
    await user.click(input);

    expect(input).toHaveAttribute('aria-activedescendant', option('Jobs').id);
    expect(option('Jobs')).toHaveAttribute('aria-selected', 'true');

    await user.keyboard('{ArrowDown}');
    expect(input).toHaveAttribute('aria-activedescendant', option('Datasets').id);
    expect(option('Jobs')).toHaveAttribute('aria-selected', 'false');

    await user.keyboard('{ArrowDown}{ArrowDown}');
    expect(input).toHaveAttribute('aria-activedescendant', option('Jobs').id);

    await user.keyboard('{ArrowUp}');
    expect(input).toHaveAttribute('aria-activedescendant', option('Create Dataset').id);
  });

  it('runs the active result on Enter and asks to close', async () => {
    const { user, input, onOpenChange, onActivate } = renderPalette();
    await user.click(input);

    await user.keyboard('{ArrowDown}{Enter}');

    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(onActivate).toHaveBeenCalledWith(DATASETS);
  });

  it('runs a result on click', async () => {
    const { user, onActivate } = renderPalette();

    await user.click(option('Create Dataset'));

    expect(onActivate).toHaveBeenCalledWith(CREATE_DATASET);
  });

  it('highlights the row under the pointer', async () => {
    const { user, input } = renderPalette();

    await user.hover(option('Datasets'));

    expect(input).toHaveAttribute('aria-activedescendant', option('Datasets').id);
  });

  it('announces the result count once the user types', async () => {
    const { user, input } = renderPalette();

    await user.type(input, 'j');

    expect(screen.getByRole('status')).toHaveTextContent('3 results');
  });

  it('says when nothing matches and points at no option', async () => {
    const { user, input } = renderPalette({ groups: [] });

    await user.type(input, 'zzz');

    expect(screen.getByText('No results for "zzz"')).toBeInTheDocument();
    expect(input).not.toHaveAttribute('aria-activedescendant');
    expect(screen.getByRole('status')).toHaveTextContent('0 results');
  });

  it('reports a search still in progress', async () => {
    const { user, input } = renderPalette({ groups: [], isSearching: true });

    await user.type(input, 'll');

    expect(screen.getByRole('status')).toHaveTextContent('Searching...');
  });
});
