// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { StudioDataViewDownloadButton } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewDownloadButton';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ComponentProps } from 'react';

interface Item {
  id: string;
  name: string;
  details?: object;
}

type RootProps = ComponentProps<typeof DataView.Root<Item>>;

const ITEMS: Item[] = [
  { id: '1', name: '=HYPERLINK("http://example.com","x")', details: { score: 1 } },
  { id: '2', name: 'plain' },
];

const makeColumns: RootProps['makeColumns'] = ({ accessor }, { rowSelectionColumn }) => [
  rowSelectionColumn(),
  accessor('name', { header: 'Name' }),
  accessor('details', { header: 'Details', cell: () => null }),
];

const Harness = (props: DataView.DownloadButtonProps) => {
  const state = DataView.useDataViewState();
  return (
    <DataView.Root data={ITEMS} makeColumns={makeColumns} state={state}>
      <StudioDataViewDownloadButton {...props} />
    </DataView.Root>
  );
};

const download = async (props: DataView.DownloadButtonProps = {}) => {
  const user = userEvent.setup();
  const onClick = vi.fn<NonNullable<DataView.DownloadButtonProps['onClick']>>();
  render(<Harness {...props} onClick={onClick} />);
  await user.click(screen.getByRole('button', { name: 'Download data' }));
  return onClick.mock.calls[0][0].content;
};

describe('StudioDataViewDownloadButton', () => {
  beforeEach(() => {
    vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:test');
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('exports formulas as text and objects as JSON', async () => {
    expect(await download()).toBe(
      [
        'Name,Details',
        '"\'=HYPERLINK(""http://example.com"",""x"")","{""score"":1}"',
        'plain,',
      ].join('\n')
    );
  });

  it('uses a custom prepareDownload', async () => {
    const prepareDownload: DataView.DownloadButtonProps['prepareDownload'] = ({ rows }) => ({
      content: `${rows.length} rows`,
      mimeType: 'text/plain',
    });

    expect(await download({ prepareDownload })).toBe('2 rows');
  });
});
