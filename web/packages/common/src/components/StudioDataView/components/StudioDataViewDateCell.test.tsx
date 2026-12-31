// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { StudioDataViewDateCell } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewDateCell';
import { makeDateFormatter } from '@nemo/common/src/components/StudioDataView/utils/formatters';
import { render, screen } from '@testing-library/react';
import type { ComponentProps } from 'react';

interface Item {
  created: string;
}

type MakeColumns = ComponentProps<typeof DataView.Root<Item>>['makeColumns'];

const CREATED = '2026-12-30T15:43:00';

const Harness = ({ makeColumns }: { makeColumns: MakeColumns }) => {
  const state = DataView.useDataViewState();
  return (
    <DataView.Root data={[{ created: CREATED }]} makeColumns={makeColumns} state={state}>
      <DataView.TableContent />
    </DataView.Root>
  );
};

describe('StudioDataViewDateCell', () => {
  it('renders the default format', () => {
    render(
      <Harness
        makeColumns={({ accessor }) => [
          accessor('created', { header: 'Created', cell: StudioDataViewDateCell }),
        ]}
      />
    );

    expect(screen.getByText('12/30/2026 03:43 PM')).toBeInTheDocument();
  });

  it('reads a custom format as a date-fns pattern', () => {
    render(
      <Harness
        makeColumns={({ accessor }) => [
          accessor('created', {
            header: 'Created',
            cell: StudioDataViewDateCell({ format: 'yyyy-MM-dd' }),
          }),
        ]}
      />
    );

    expect(screen.getByText('2026-12-30')).toBeInTheDocument();
  });
});

describe('makeDateFormatter', () => {
  it('reads the format as a date-fns pattern', () => {
    expect(makeDateFormatter('yyyy-MM-dd')(CREATED)).toBe('2026-12-30');
  });
});
