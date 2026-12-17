// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useInnerDataViewContext } from '@nemo/common/src/components/DataView/internal';
import { LayoutGrid, LayoutList } from '@nemo/icons/icons';
import { SegmentedControl, type SegmentedControlProps } from '@nvidia/foundations-react-core';
import type { JSX, ReactElement } from 'react';

interface StudioDataViewLayoutToggleItem {
  label: string;
  icon: ReactElement;
  value: string;
}

export const DEFAULT_LAYOUT_TOGGLE_ITEMS: StudioDataViewLayoutToggleItem[] = [
  { label: 'Table view', icon: <LayoutList />, value: 'table' },
  { label: 'Card view', icon: <LayoutGrid />, value: 'card' },
];

export function StudioDataViewLayoutToggle({
  items = DEFAULT_LAYOUT_TOGGLE_ITEMS,
  ...props
}: Omit<SegmentedControlProps, 'items' | 'value' | 'defaultValue' | 'onValueChange'> & {
  items?: StudioDataViewLayoutToggleItem[];
}): JSX.Element {
  const {
    state: { displayMode },
  } = useInnerDataViewContext();
  return (
    <SegmentedControl
      aria-label="View"
      {...props}
      value={displayMode.state}
      onValueChange={displayMode.set}
      items={items.map(({ label, icon, value }) => ({
        value,
        'aria-label': label,
        children: icon,
      }))}
    />
  );
}
