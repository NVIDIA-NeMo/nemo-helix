// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Shortcut } from '@studio/components/CommandPalette/shortcuts';
import type { ReactNode } from 'react';

/** Palette sections, in display order. */
export const COMMAND_SECTIONS = ['Navigation', 'Actions', 'Workspaces', 'Help'] as const;
export type CommandSection = (typeof COMMAND_SECTIONS)[number];

export interface StudioCommand {
  /** Unique across all registered commands, e.g. `nav.agents` or `view.toggle-sidebar`. */
  readonly id: string;
  readonly title: string;
  readonly section: CommandSection;
  /** Extra words the palette filter matches, such as "preferences" for Settings. */
  readonly keywords?: readonly string[];
  /** Within a section, give every command an icon or none of them. */
  readonly icon?: ReactNode;
  readonly shortcut?: Shortcut;
  /**
   * Let the shortcut fire while focus is in a text field or dialog. Reserve for modifier chords
   * such as `Mod+K`; a plain key would swallow typing.
   */
  readonly global?: boolean;
  /** Reachable only by its shortcut; listed in the shortcuts sheet but not the palette. */
  readonly hidden?: boolean;
  readonly perform: () => void;
}
