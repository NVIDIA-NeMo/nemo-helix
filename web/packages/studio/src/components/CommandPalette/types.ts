// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ReactNode } from 'react';

/** One row in the command palette: a page, an action, or a workspace entity. */
export interface CommandItem {
  /** Unique across the palette, e.g. `page:jobs` or `model:llama-3`. Also keys the option's DOM id. */
  readonly id: string;
  readonly label: string;
  /** Heading of the group the row is listed under, e.g. "Pages" or "Models". */
  readonly group: string;
  /** Secondary text shown at the end of the row, e.g. the side-nav section a page sits in. */
  readonly description?: string;
  /** Extra words the filter matches on but the row doesn't show. */
  readonly keywords?: readonly string[];
  readonly icon?: ReactNode;
  /** Where picking the row goes, unless `onSelect` is set. */
  readonly href?: string;
  /** Runs instead of navigating, e.g. to open a panel. */
  readonly onSelect?: () => void;
}

export interface CommandGroup {
  readonly heading: string;
  readonly items: readonly CommandItem[];
}
