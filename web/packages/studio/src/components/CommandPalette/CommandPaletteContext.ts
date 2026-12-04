// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { createContext, useContext } from 'react';

export interface CommandPaletteContextValue {
  readonly openPalette: () => void;
}

export const CommandPaletteContext = createContext<CommandPaletteContextValue | null>(null);

/** The palette's controls, or null outside a workspace or while the palette is off. */
export const useCommandPalette = (): CommandPaletteContextValue | null =>
  useContext(CommandPaletteContext);
