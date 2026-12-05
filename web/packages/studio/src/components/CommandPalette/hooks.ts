// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  ActionsContext,
  StateContext,
  type CommandRegistryState,
} from '@studio/components/CommandPalette/context';
import type { StudioCommand } from '@studio/components/CommandPalette/types';
import { useContext, useEffect, useId } from 'react';

/** Registry actions, or null when the palette is off (no provider mounted). */
export const useCommandRegistryActions = () => useContext(ActionsContext);

export const useCommandRegistryState = (): CommandRegistryState => {
  const state = useContext(StateContext);
  if (!state) throw new Error('useCommandRegistryState must be used inside CommandRegistry');
  return state;
};

/**
 * Contribute commands for as long as the calling component is mounted. Memoize the array: a new
 * array re-registers. A no-op without a provider, so callers need not check the feature flag.
 */
export const useRegisterCommands = (commands: readonly StudioCommand[]) => {
  const actions = useContext(ActionsContext);
  const sourceId = useId();
  // Updated in place, not unregistered and re-added, so a source whose commands change (the
  // theme toggle's title) keeps its position in the palette and the shortcuts sheet.
  useEffect(() => {
    actions?.register(sourceId, commands);
  }, [actions, sourceId, commands]);
  useEffect(() => () => actions?.unregister(sourceId), [actions, sourceId]);
};
