// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  KeyValueRowsEditor,
  type KeyValueRowsEditorProps,
} from '@nemo/common/src/components/KeyValueRowsEditor';
import {
  createKeyValueRow,
  type KeyValueRow,
  withMinimumOneRow,
} from '@nemo/common/src/components/KeyValueRowsEditor/createKeyValueRow';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';

const ROWS: KeyValueRow[] = [
  { id: 'a', key: 'FOO', value: '1' },
  { id: 'b', key: 'BAR', value: '2' },
];

const renderEditor = ({
  rows: initialRows = ROWS,
  ...props
}: Partial<Omit<KeyValueRowsEditorProps, 'onChange'>> = {}) => {
  const onChange = vi.fn();

  const Harness = () => {
    const [rows, setRows] = useState(initialRows);
    return (
      <KeyValueRowsEditor
        aria-label="Pairs"
        {...props}
        rows={rows}
        onChange={(next) => {
          onChange(next);
          setRows(next);
        }}
      />
    );
  };

  render(<Harness />);
  return { onChange, user: userEvent.setup() };
};

describe('KeyValueRowsEditor', () => {
  beforeAll(() => vi.unstubAllGlobals());

  it('names each control after its row and adds no blank row', () => {
    const { onChange } = renderEditor();

    expect(screen.getByRole('group', { name: 'Pairs' })).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: 'Key 1' })).toHaveValue('FOO');
    expect(screen.getByRole('textbox', { name: 'Value 2' })).toHaveValue('2');
    expect(screen.getByRole('button', { name: 'Remove row 2' })).toBeEnabled();
    expect(screen.getAllByRole('textbox')).toHaveLength(4);
    expect(onChange).not.toHaveBeenCalled();
  });

  it('shows only the Add button when there are no rows', () => {
    renderEditor({ rows: [], addLabel: 'Add Variable' });

    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(screen.getAllByRole('button')).toEqual([
      screen.getByRole('button', { name: 'Add Variable' }),
    ]);
  });

  it('adds a blank row and focuses its key', async () => {
    const { user } = renderEditor();

    await user.click(screen.getByRole('button', { name: 'Add' }));

    expect(screen.getByRole('textbox', { name: 'Key 3' })).toHaveValue('');
    await waitFor(() => expect(screen.getByRole('textbox', { name: 'Key 3' })).toHaveFocus());
  });

  it('edits a row without touching the others', async () => {
    const { onChange, user } = renderEditor();

    await user.type(screen.getByRole('textbox', { name: 'Value 2' }), '3');

    expect(onChange).toHaveBeenLastCalledWith([ROWS[0], { id: 'b', key: 'BAR', value: '23' }]);
    expect(screen.getAllByRole('textbox')).toHaveLength(4);
  });

  it('removes a row and moves focus to the row that takes its place', async () => {
    const { onChange, user } = renderEditor();

    await user.click(screen.getByRole('button', { name: 'Remove row 1' }));

    expect(onChange).toHaveBeenLastCalledWith([ROWS[1]]);
    expect(screen.getByRole('textbox', { name: 'Key 1' })).toHaveValue('BAR');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Remove row 1' })).toHaveFocus());
  });

  it('can remove the last remaining row', async () => {
    const { onChange, user } = renderEditor({ rows: [ROWS[0]] });

    await user.click(screen.getByRole('button', { name: 'Remove row 1' }));

    expect(onChange).toHaveBeenLastCalledWith([]);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Add' })).toHaveFocus());
  });

  it('disables every control', () => {
    renderEditor({ disabled: true });

    for (const control of [...screen.getAllByRole('textbox'), ...screen.getAllByRole('button')]) {
      expect(control).toBeDisabled();
    }
  });

  it('uses custom column headers and input names', () => {
    renderEditor({
      keyColumn: { header: 'Name', getInputLabel: (position) => `Variable name ${position}` },
    });

    expect(screen.getByText('Name')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: 'Variable name 1' })).toHaveValue('FOO');
  });
});

describe('createKeyValueRow', () => {
  it('gives each row its own id', () => {
    const first = createKeyValueRow();

    expect(first).toEqual({ id: expect.any(String), key: '', value: '' });
    expect(createKeyValueRow().id).not.toBe(first.id);
  });
});

describe('withMinimumOneRow', () => {
  it('returns one blank row for an empty list and leaves other lists alone', () => {
    expect(withMinimumOneRow([])).toEqual([{ id: expect.any(String), key: '', value: '' }]);
    expect(withMinimumOneRow(ROWS)).toBe(ROWS);
  });
});
