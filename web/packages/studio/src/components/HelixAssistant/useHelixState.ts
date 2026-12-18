// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { HelixActivity } from '@studio/components/HelixAssistant/helixActivity';
import { useEffect, useState } from 'react';

/** What the launcher shows: the floating chat bubble when idle, otherwise an animated state icon. */
export type HelixState = 'idle' | 'thinking' | HelixActivity | 'input' | 'done';

/** A tool's icon stays up this long after its call ends, so quick back-to-back calls don't strobe. */
export const ACTIVITY_HOLD_MS = 2_000;

interface UseHelixStateOptions {
  /** What the in-flight tool call is doing, if it matches a state icon. */
  activity: HelixActivity | null;
  /** Whether a run is in progress. */
  isRunning: boolean;
  /** Whether the agent is blocked on a question or permission request from the user. */
  isAwaitingUserInput: boolean;
  /** Whether the latest run just finished successfully (see useHelixCelebration). */
  isCelebrating: boolean;
}

/**
 * Picks the launcher's state. Precedence: waiting on the user, then a tool activity (building or
 * reading docs), then thinking, then a just-finished "done", then idle.
 *
 * A new activity shows immediately; when it stops it is held for a moment (so a run of quick tool
 * calls reads as one steady state) unless the whole run has ended.
 */
export const useHelixState = ({
  activity,
  isRunning,
  isAwaitingUserInput,
  isCelebrating,
}: UseHelixStateOptions): HelixState => {
  const [heldActivity, setHeldActivity] = useState<HelixActivity | null>(null);

  useEffect(() => {
    if (!isRunning) {
      setHeldActivity(null);
      return;
    }
    if (activity) {
      setHeldActivity(activity);
      return;
    }

    const timer = setTimeout(() => setHeldActivity(null), ACTIVITY_HOLD_MS);
    return () => clearTimeout(timer);
  }, [activity, isRunning]);

  if (isAwaitingUserInput) {
    return 'input';
  }
  if (isRunning) {
    return heldActivity ?? 'thinking';
  }
  if (isCelebrating) {
    return 'done';
  }
  return 'idle';
};
