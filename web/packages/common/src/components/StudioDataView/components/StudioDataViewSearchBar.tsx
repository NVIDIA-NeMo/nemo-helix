// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  SearchBar as KuiSearchBar,
  useInnerDataViewContext,
  type DataViewSearchBarProps,
} from '@nemo/common/src/components/DataView';
import { useCallback, useEffect, useRef, type JSX } from 'react';

export function StudioDataViewSearchBar(props: DataViewSearchBarProps): JSX.Element {
  const { state } = useInnerDataViewContext();
  const { state: search, set: setSearch } = state.searchBar;
  const { goToFirstPage } = state.pagination;
  const lastSent = useRef(search);

  useEffect(() => {
    lastSent.current = search;
  }, [search]);

  const handleChange = useCallback(
    (value: string) => {
      if (value !== lastSent.current) {
        lastSent.current = value;
        setSearch(value);
        goToFirstPage();
      }
    },
    [setSearch, goToFirstPage]
  );
  return <KuiSearchBar onValueChange={handleChange} {...props} />;
}
