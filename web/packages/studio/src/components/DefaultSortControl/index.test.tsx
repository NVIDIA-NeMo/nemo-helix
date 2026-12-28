// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DefaultSortControl } from '@studio/components/DefaultSortControl';
import { menuFor } from '@studio/tests/util/menuFor';
import { fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';

const THREE_FIELDS = '-created_at,name,-cost_usd.mean';

const renderControl = (initialValue = THREE_FIELDS, disabled = false) => {
  const onChange = vi.fn();
  const Harness = () => {
    const [value, setValue] = useState(initialValue);
    return (
      <>
        <DefaultSortControl
          value={value}
          disabled={disabled}
          onChange={(next) => {
            onChange(next);
            setValue(next);
          }}
        />
        <button type="button" onClick={() => setValue('-run_count')}>
          Load
        </button>
      </>
    );
  };
  render(<Harness />);
  return { onChange, user: userEvent.setup() };
};

const shownFields = () =>
  screen
    .getAllByRole('combobox', { name: /^Sort field \d+$/ })
    .map((element) => element.textContent);

describe('DefaultSortControl', () => {
  it('names the group and shows the fields in order', () => {
    const { onChange } = renderControl();

    expect(screen.getByRole('group', { name: 'Default Sort' })).toBeInTheDocument();
    expect(shownFields()).toEqual(['Created', 'Name', 'Avg Cost']);
    expect(onChange).not.toHaveBeenCalled();
  });

  it('falls back to the default sort when the value is empty', () => {
    const { onChange } = renderControl('');

    expect(shownFields()).toEqual(['Created']);
    expect(screen.getByRole('button', { name: 'Remove row 1' })).toBeDisabled();
    expect(onChange).not.toHaveBeenCalled();
  });

  it('moves a field with the keyboard and keeps its row element', async () => {
    const { onChange, user } = renderControl();
    const handle = screen.getByRole('button', { name: 'Move row 1' });

    handle.focus();
    await user.keyboard('{End}');

    expect(onChange).toHaveBeenLastCalledWith('name,-cost_usd.mean,-created_at');
    expect(shownFields()).toEqual(['Name', 'Avg Cost', 'Created']);
    expect(screen.getByRole('button', { name: 'Move row 3' })).toBe(handle);
  });

  it('moves a field from its row menu', async () => {
    const { onChange, user } = renderControl();

    const trigger = screen.getByRole('button', { name: 'Actions for row 3' });
    await user.click(trigger);
    const menu = within(menuFor(trigger));
    expect(menu.getByRole('menuitem', { name: 'Move down' })).toBeDisabled();
    await user.click(menu.getByRole('menuitem', { name: 'Move up' }));

    expect(onChange).toHaveBeenLastCalledWith('-created_at,-cost_usd.mean,name');
  });

  it('adds, changes and removes fields', async () => {
    const { onChange, user } = renderControl('-created_at');

    await user.click(screen.getByRole('button', { name: 'Add Sort Field' }));
    expect(onChange).toHaveBeenLastCalledWith('-created_at,-name');

    const direction = screen.getByRole('radiogroup', { name: 'Sort direction 2' });
    await user.click(within(direction).getByRole('radio', { name: 'Asc' }));
    expect(onChange).toHaveBeenLastCalledWith('-created_at,name');

    await user.click(screen.getByRole('button', { name: 'Remove row 1' }));
    expect(onChange).toHaveBeenLastCalledWith('name');
  });

  it('shows a new value set from outside', async () => {
    const { user } = renderControl();

    await user.click(screen.getByRole('button', { name: 'Load' }));

    expect(shownFields()).toEqual(['Run Count']);
  });

  it('cannot be changed while disabled', () => {
    const { onChange } = renderControl(THREE_FIELDS, true);

    for (const name of ['Move row 1', 'Remove row 1', 'Actions for row 1', 'Add Sort Field']) {
      expect(screen.getByRole('button', { name })).toBeDisabled();
    }
    for (const radio of screen.getAllByRole('radio')) {
      expect(radio).toBeDisabled();
    }
    fireEvent.keyDown(screen.getByRole('button', { name: 'Move row 1' }), { key: 'ArrowDown' });
    expect(onChange).not.toHaveBeenCalled();
  });
});
