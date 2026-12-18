// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CheckCircle, MagnifyingGlass, Pencil, Sparkle, Wrench } from '@nemo/icons/icons';
import { ChatBubbleIcon } from '@studio/components/HelixAssistant/ChatBubbleIcon';
import type { HelixState } from '@studio/components/HelixAssistant/useHelixState';
import type { FC } from 'react';

type ActiveHelixState = Exclude<HelixState, 'idle'>;

interface StateIconConfig {
  readonly Icon: typeof Sparkle;
  /** Full class strings (not built at runtime) so Tailwind can see them. */
  readonly animationClassName: string;
}

const STATE_ICONS: Readonly<Record<ActiveHelixState, StateIconConfig>> = {
  thinking: {
    Icon: Sparkle,
    animationClassName: 'motion-safe:animate-[helix-twinkle_1.4s_ease-in-out_infinite]',
  },
  building: {
    Icon: Wrench,
    animationClassName: 'motion-safe:animate-[helix-wrench_0.9s_ease-in-out_infinite]',
  },
  docs: {
    Icon: MagnifyingGlass,
    animationClassName: 'motion-safe:animate-[helix-sweep_1.6s_ease-in-out_infinite]',
  },
  input: {
    Icon: Pencil,
    animationClassName: 'motion-safe:animate-[helix-write_1.8s_ease-in-out_infinite]',
  },
  done: {
    Icon: CheckCircle,
    animationClassName: 'motion-safe:animate-[helix-done_0.9s_ease-out_both]',
  },
};

interface HelixStateIconProps {
  /** What the assistant is doing; `idle` shows the floating chat bubble. */
  readonly state: HelixState;
  /** While the user drags the launcher the idle float holds still. */
  readonly isDragging: boolean;
}

/**
 * The launcher's icon. When idle, the chat bubble floats gently; while the assistant works, it
 * cross-fades to an animated icon for the current state. Decorative: the launcher button carries
 * the label and its status text announces the state.
 */
export const HelixStateIcon: FC<HelixStateIconProps> = ({ state, isDragging }) => {
  const isIdle = state === 'idle';
  const stateIcon = isIdle ? null : STATE_ICONS[state];

  return (
    <span
      aria-hidden="true"
      className="relative size-8"
      data-testid="helix-state-icon"
      data-state={state}
    >
      <span
        className={`absolute inset-0 transition-[opacity,scale] duration-200 ease-out motion-reduce:transition-none ${
          isIdle
            ? `scale-100 opacity-100 motion-safe:animate-[helix-float_6s_ease-in-out_infinite] ${
                isDragging ? '[animation-play-state:paused]' : ''
              }`
            : 'scale-75 opacity-0'
        }`}
        data-testid="helix-chat-bubble"
      >
        <ChatBubbleIcon className="size-8" data-testid="helix-chat-bubble-icon" />
      </span>
      {stateIcon ? (
        // Keyed by state so each change fades the new icon in and restarts its animation.
        <span
          key={state}
          className="absolute inset-0 flex items-center justify-center transition-[opacity,scale] duration-200 ease-out motion-reduce:transition-none starting:scale-75 starting:opacity-0"
        >
          <span
            className={`flex items-center justify-center ${stateIcon.animationClassName}`}
            data-testid={`helix-state-icon-${state}`}
          >
            <stateIcon.Icon size="28" variant="fill" />
          </span>
        </span>
      ) : null}
    </span>
  );
};
