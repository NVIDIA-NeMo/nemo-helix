// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  VerticalNavItem,
  VerticalNavListItem,
  VerticalNavSubList,
  VerticalNavSubListItem,
} from '@nvidia/foundations-react-core';
import type { ComponentPropsWithoutRef, ReactNode } from 'react';

export interface NavSubItem {
  id: string;
  slotLabel?: ReactNode;
  slotIcon?: ReactNode;
  href?: string;
  active?: boolean;
  /** Starts loading the page `href` opens. Runs on hover and focus, so it must be idempotent. */
  prefetch?: () => Promise<void>;
  attributes?: {
    VerticalNavItem?: Omit<ComponentPropsWithoutRef<typeof VerticalNavItem>, 'children'>;
    VerticalNavSubListItem?: ComponentPropsWithoutRef<typeof VerticalNavSubListItem>;
  };
}

export interface NavItem {
  id: string;
  slotLabel?: ReactNode;
  slotIcon?: ReactNode;
  href?: string;
  active?: boolean;
  /** Whether a parent's sub-list starts expanded. Defaults to open. */
  defaultOpen?: boolean;
  /** Starts loading the page `href` opens. Runs on hover and focus, so it must be idempotent. */
  prefetch?: () => Promise<void>;
  subItems?: NavSubItem[];
  attributes?: {
    VerticalNavItem?: Omit<ComponentPropsWithoutRef<typeof VerticalNavItem>, 'children'>;
    VerticalNavListItem?: ComponentPropsWithoutRef<typeof VerticalNavListItem>;
    VerticalNavSubList?: ComponentPropsWithoutRef<typeof VerticalNavSubList>;
  };
}

export type NavInputItem = NavItem | { group?: string; items: NavItem[] };

export interface Props {
  items: NavInputItem[];
  collapsed?: boolean;
}

export interface NavGroup {
  groupLabel?: string;
  items: NavItem[];
}
