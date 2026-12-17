// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Shortcut } from '@studio/components/CommandPalette/shortcuts';
import type { ReactNode } from 'react';

/** Ids of commands a page registers. Pages reuse the same ids, e.g. every list's `page.create`. */
export const PAGE_COMMAND_PREFIX = 'page.';
/** Ids of the "Switch to" commands, one per recent workspace that still exists. */
export const WORKSPACE_COMMAND_PREFIX = 'workspace.';
/** Ids of the palette's own Recent rows; reserved, so no registered command may start with it. */
export const RECENT_COMMAND_PREFIX = 'recent.';

/**
 * Sections pages and plugins register into, in display order. The palette adds two of its own
 * around these: Recent (only before you type) and Resources (search results).
 */
export const COMMAND_SECTIONS = [
  'Current page',
  'Navigation',
  'Actions',
  'Workspaces',
  'Help',
] as const;
export type CommandSection = (typeof COMMAND_SECTIONS)[number];

export interface StudioCommand {
  readonly id: string;
  readonly title: string;
  readonly section: CommandSection;
  readonly keywords?: readonly string[];
  /** Within a section, give every command an icon or none of them. */
  readonly icon?: ReactNode;
  readonly shortcut?: Shortcut;
  /** Fires even in text fields and dialogs. Modifier chords only. */
  readonly global?: boolean;
  /** Shown in the shortcuts sheet but not the palette. */
  readonly hidden?: boolean;
  /**
   * The Studio path the command navigates to, if any. The palette prefetches that page's code
   * while the row is highlighted, and Recent can reopen it after the command is gone.
   */
  readonly path?: string;
  readonly perform: () => void;
}

/** A registered command with the user's shortcut override applied. */
export interface ResolvedCommand extends StudioCommand {
  readonly defaultShortcut?: Shortcut;
  readonly shortcutOverridden: boolean;
}

/** User shortcut overrides by command id. `null` clears the shortcut. */
export type ShortcutOverrides = Readonly<Record<string, Shortcut | null>>;
