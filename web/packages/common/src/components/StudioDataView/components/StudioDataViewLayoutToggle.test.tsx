// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  DataViewContext,
  type useInnerDataViewContext,
} from '@nemo/common/src/components/DataView';
import { StudioDataViewLayoutToggle } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewLayoutToggle';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { type ComponentProps, useState } from 'react';

function Harness({
  defaultDisplayMode = 'table',
  ...props
}: { defaultDisplayMode?: string } & ComponentProps<typeof StudioDataViewLayoutToggle>) {
  const [displayMode, setDisplayMode] = useState(defaultDisplayMode);
  const store = {
    state: { displayMode: { state: displayMode, set: setDisplayMode } },
  } as unknown as ReturnType<typeof useInnerDataViewContext>;
  return (
    <DataViewContext value={store}>
      <StudioDataViewLayoutToggle {...props} />
      <output>{displayMode}</output>
    </DataViewContext>
  );
}

describe('StudioDataViewLayoutToggle', () => {
  it('renders an icon-only "View" radio group with table and card segments', () => {
    render(<Harness />);

    expect(screen.getByRole('radiogroup', { name: 'View' })).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: 'Table view' })).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: 'Card view' })).toBeInTheDocument();
  });

  it('checks the segment for the current display mode', () => {
    render(<Harness defaultDisplayMode="card" />);

    expect(screen.getByRole('radio', { name: 'Card view' })).toBeChecked();
    expect(screen.getByRole('radio', { name: 'Table view' })).not.toBeChecked();
  });

  it('sets the display mode when a segment is selected', async () => {
    const user = userEvent.setup();
    render(<Harness />);

    await user.click(screen.getByRole('radio', { name: 'Card view' }));

    expect(screen.getByRole('status')).toHaveTextContent('card');
    expect(screen.getByRole('radio', { name: 'Card view' })).toBeChecked();

    await user.click(screen.getByRole('radio', { name: 'Table view' }));

    expect(screen.getByRole('status')).toHaveTextContent('table');
  });

  it('renders custom items', () => {
    render(
      <Harness
        defaultDisplayMode="list"
        items={[
          { label: 'List view', icon: <span />, value: 'list' },
          { label: 'Grid view', icon: <span />, value: 'grid' },
        ]}
      />
    );

    expect(screen.getByRole('radio', { name: 'List view' })).toBeChecked();
    expect(screen.queryByRole('radio', { name: 'Table view' })).not.toBeInTheDocument();
  });
});
