// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  SearchBar as KuiSearchBar,
  useInnerDataViewContext,
  type DataViewSearchBarProps,
} from '@nemo/common/src/components/DataView/internal';
import { useCallback, type JSX } from 'react';

export function SearchBar(props: DataViewSearchBarProps): JSX.Element {
  const { state } = useInnerDataViewContext();
  const { state: search, set: setSearch } = state.searchBar;
  const { goToFirstPage } = state.pagination;
  const handleChange = useCallback(
    (value: string) => {
      if (value !== search) {
        setSearch(value);
        goToFirstPage();
      }
    },
    [search, setSearch, goToFirstPage]
  );
  return <KuiSearchBar onValueChange={handleChange} {...props} />;
}
