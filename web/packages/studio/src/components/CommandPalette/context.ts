// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { StudioCommand } from '@studio/components/CommandPalette/types';
import { createContext } from 'react';

export interface CommandRegistryActions {
  register: (sourceId: string, commands: readonly StudioCommand[]) => void;
  unregister: (sourceId: string) => void;
  setPaletteOpen: (open: boolean | ((prev: boolean) => boolean)) => void;
  setHelpOpen: (open: boolean) => void;
}

export interface CommandRegistryState {
  commands: readonly StudioCommand[];
  paletteOpen: boolean;
  helpOpen: boolean;
  singleKeyShortcutsEnabled: boolean;
  setSingleKeyShortcutsEnabled: (enabled: boolean) => void;
  isMac: boolean;
}

// Split so components that only register commands never re-render when the command list changes.
export const ActionsContext = createContext<CommandRegistryActions | null>(null);
export const StateContext = createContext<CommandRegistryState | null>(null);
