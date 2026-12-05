// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Shortcut } from '@studio/components/CommandPalette/shortcuts';
import type { ReactNode } from 'react';

/** Palette sections, in display order. */
export const COMMAND_SECTIONS = ['Navigation', 'Actions', 'Workspaces', 'Help'] as const;
export type CommandSection = (typeof COMMAND_SECTIONS)[number];

export interface StudioCommand {
  readonly id: string;
  readonly title: string;
  readonly section: CommandSection;
  readonly keywords?: readonly string[];
  /** Within a section, give every command an icon or none of them. */
  readonly icon?: ReactNode;
  /** The default shortcut. Users can remap or clear it from the shortcuts sheet. */
  readonly shortcut?: Shortcut;
  /** Fires even in text fields and dialogs. Modifier chords only. */
  readonly global?: boolean;
  /** Shown in the shortcuts sheet but not the palette. */
  readonly hidden?: boolean;
  readonly perform: () => void;
}

/** A registered command with the user's shortcut override applied. */
export interface ResolvedCommand extends StudioCommand {
  /** The shortcut the registering code asked for, before any user override. */
  readonly defaultShortcut?: Shortcut;
  /** True when the user changed or cleared the default. */
  readonly shortcutOverridden: boolean;
}

/** User shortcut overrides by command id. `null` clears the shortcut. */
export type ShortcutOverrides = Readonly<Record<string, Shortcut | null>>;
