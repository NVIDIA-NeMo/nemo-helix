// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  KeyValueRowsEditor,
  type KeyValueRowsEditorProps,
} from '@nemo/common/src/components/KeyValueRowsEditor';
import type { Meta, StoryObj } from '@storybook/react';
import { useState } from 'react';

const KeyValueRowsEditorHarness = ({
  rows: initialRows = [],
  ...props
}: Partial<Omit<KeyValueRowsEditorProps, 'onChange'>>) => {
  const [rows, setRows] = useState(initialRows);

  return (
    <div className="max-w-2xl p-density-lg">
      <KeyValueRowsEditor aria-label="Pairs" {...props} rows={rows} onChange={setRows} />
    </div>
  );
};

const meta: Meta<typeof KeyValueRowsEditorHarness> = {
  component: KeyValueRowsEditorHarness,
  title: 'Studio Common/KeyValueRowsEditor',
};

export default meta;

type Story = StoryObj<typeof KeyValueRowsEditorHarness>;

const HEADER_ROWS = [
  { id: 'content-type', key: 'Content-Type', value: 'application/json' },
  { id: 'request-id', key: 'X-Request-Id', value: '' },
];

export const Empty: Story = {
  args: { slotHeading: <h3>Environment Variables</h3>, addLabel: 'Add Variable' },
};

export const WithRows: Story = {
  args: { rows: HEADER_ROWS, keyColumn: { header: 'Header' } },
};

export const FixedKeyWidth: Story = {
  args: { rows: HEADER_ROWS, keyColumn: { size: '220px' }, inputClassName: 'font-mono' },
};

export const Disabled: Story = {
  args: { rows: HEADER_ROWS, disabled: true },
};
