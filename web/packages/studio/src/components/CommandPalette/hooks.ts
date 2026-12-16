// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  ActionsContext,
  StateContext,
  type CommandRegistryState,
} from '@studio/components/CommandPalette/context';
import type { StudioCommand } from '@studio/components/CommandPalette/types';
import { useContext, useEffect, useId } from 'react';

/** Null when the palette is off. */
export const useCommandRegistryActions = () => useContext(ActionsContext);

export const useCommandRegistryState = (): CommandRegistryState => {
  const state = useContext(StateContext);
  if (!state) {
    throw new Error('useCommandRegistryState must be used inside CommandRegistry');
  }
  return state;
};

/** Registers commands while mounted. Memoize the array; a no-op when the palette is off. */
export const useRegisterCommands = (commands: readonly StudioCommand[]) => {
  const actions = useContext(ActionsContext);
  const sourceId = useId();
  // Updated in place, so a source keeps its position when its commands change.
  useEffect(() => {
    actions?.register(sourceId, commands);
  }, [actions, sourceId, commands]);
  useEffect(() => () => actions?.unregister(sourceId), [actions, sourceId]);
};
