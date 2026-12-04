// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { SearchBar } from '@nemo/common/src/components/DataView/internal/SearchBar';
import { PAGE_SEARCH_INPUT_SELECTOR } from '@nemo/common/src/constants/pageSearch';
import { render, screen } from '@testing-library/react';

vi.mock('@nemo/common/src/components/DataView/internal/context', () => ({
  useInnerDataViewContext: () => ({
    state: {
      searchBar: { state: '', set: vi.fn() },
      pagination: { goToFirstPage: vi.fn() },
    },
  }),
}));

describe('SearchBar', () => {
  it('marks its input as the page search the / shortcut focuses', () => {
    render(<SearchBar placeholder="Search jobs" />);

    // eslint-disable-next-line testing-library/no-node-access
    expect(document.querySelector(PAGE_SEARCH_INPUT_SELECTOR)).toBe(
      screen.getByPlaceholderText('Search jobs')
    );
  });
});
