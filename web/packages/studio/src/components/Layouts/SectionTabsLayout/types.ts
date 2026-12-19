// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

export interface SectionTab {
  readonly value: string;
  readonly label: string;
  /** The tab's own route. The tab stays selected on any path under it. */
  readonly href: string;
  /** Replaces the section's description while this tab is open. */
  readonly description?: string;
}

export interface SectionTabsLayoutProps {
  /** The section's name: its heading on every tab, and its breadcrumb. */
  readonly heading: string;
  readonly description: string;
  readonly tabs: readonly SectionTab[];
}
