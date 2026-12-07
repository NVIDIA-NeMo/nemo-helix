// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Spinner, Text } from '@nvidia/foundations-react-core';
import type { StartTemplate } from '@studio/components/StartOptions/types';
import type { FC } from 'react';

interface StartCardProps {
  readonly name: string;
  readonly description: string;
  readonly icon?: StartTemplate['icon'];
  readonly iconColor?: string;
  readonly onClick: () => void;
  readonly disabled?: boolean;
  /** Replaces the description and swaps the icon for a spinner while this card is being set up. */
  readonly pendingLabel?: string;
}

/** The one card used for every pickable way in: each template, and the full form. */
export const StartCard: FC<StartCardProps> = ({
  name,
  description,
  icon: Icon,
  iconColor,
  onClick,
  disabled = false,
  pendingLabel,
}) => (
  <button
    type="button"
    onClick={onClick}
    disabled={disabled}
    className="border-base bg-surface-raised hover:bg-interaction-hover active:bg-interaction-hover focus-visible:outline-brand flex w-full cursor-pointer items-start gap-3 rounded-[var(--radius-md)] border px-4 py-3 text-left transition-colors disabled:cursor-not-allowed disabled:opacity-60 disabled:hover:bg-surface-raised"
  >
    {pendingLabel ? (
      <span className="flex h-6 shrink-0 items-center">
        <Spinner size="small" aria-label={pendingLabel} />
      </span>
    ) : Icon ? (
      <span className="flex h-6 shrink-0 items-center">
        <Icon size="16" color={iconColor} aria-hidden />
      </span>
    ) : null}
    <span className="flex min-w-0 flex-col gap-1">
      <Text kind="label/semibold/md">{name}</Text>
      <Text
        kind="label/regular/md"
        className="text-secondary"
        role={pendingLabel ? 'status' : undefined}
      >
        {pendingLabel ?? description}
      </Text>
    </span>
  </button>
);
