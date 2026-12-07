// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Robot } from '@nemo/icons/icons';
import { Avatar, type AvatarProps } from '@nvidia/foundations-react-core';
import {
  ClaudeLogo,
  LangChainLogo,
  OpenAiLogo,
} from '@studio/components/Layouts/CreatePageLayout/BrandLogos';
import { type ComponentType, type FC, useEffect, useState } from 'react';

interface CycleIconProps {
  readonly size?: string;
}

export interface CycleIcon {
  readonly name: string;
  readonly Icon: ComponentType<CycleIconProps>;
}

const BrandRobot: FC<CycleIconProps> = ({ size }) => (
  <span className="text-brand flex h-full w-full" aria-hidden>
    <Robot size={size} />
  </span>
);

const DEFAULT_CYCLE_ICONS: readonly CycleIcon[] = [
  { name: 'Claude', Icon: ClaudeLogo },
  { name: 'OpenAI', Icon: OpenAiLogo },
  { name: 'Robot', Icon: BrandRobot },
  { name: 'LangChain', Icon: LangChainLogo },
];

export interface IconCycleAvatarProps {
  readonly icons?: readonly CycleIcon[];
  /** Time each icon rests in place, in ms. */
  readonly holdMs?: number;
  readonly size?: AvatarProps['size'];
  readonly paused?: boolean;
}

/** Keep in step with the `duration-500` class below. */
const TRANSITION_MS = 500;

const ITEM_BASE =
  'absolute inset-0 grid place-items-center text-primary will-change-[translate,scale,opacity] ' +
  'ease-[cubic-bezier(0.4,0,0.2,1)]';
// Only the entering and exiting icons animate; the rest snap back to the right, unseen.
const ITEM_ACTIVE =
  'translate-x-0 scale-100 opacity-100 transition-[translate,scale,opacity] duration-500';
const ITEM_EXITING =
  '-translate-x-full scale-60 opacity-0 transition-[translate,scale,opacity] duration-500 ' +
  'motion-reduce:translate-x-0 motion-reduce:scale-100';
const ITEM_WAITING =
  'translate-x-full scale-60 opacity-0 motion-reduce:translate-x-0 motion-reduce:scale-100';

const itemClass = (offset: number, count: number): string => {
  if (offset === 0) return `${ITEM_BASE} ${ITEM_ACTIVE}`;
  if (offset === count - 1) return `${ITEM_BASE} ${ITEM_EXITING}`;
  return `${ITEM_BASE} ${ITEM_WAITING}`;
};

/**
 * A KUI Avatar that cycles icons right to left with a slide, fade and scale blend. Under
 * `prefers-reduced-motion` the slide and scale drop out and the icons just cross-fade.
 */
export const IconCycleAvatar: FC<IconCycleAvatarProps> = ({
  icons = DEFAULT_CYCLE_ICONS,
  holdMs = 2500,
  size = 'xxlarge',
  paused = false,
}) => {
  const [activeIndex, setActiveIndex] = useState(0);
  const count = icons.length;

  useEffect(() => {
    if (paused || count < 2) return;
    const id = window.setTimeout(
      () => setActiveIndex((index) => (index + 1) % count),
      holdMs + TRANSITION_MS
    );
    return () => window.clearTimeout(id);
  }, [activeIndex, paused, count, holdMs]);

  const active = icons[activeIndex % Math.max(count, 1)];

  return (
    <Avatar
      size={size}
      role="img"
      aria-label={active ? `${active.name} logo` : 'Logo'}
      className="bg-surface-raised"
      attributes={{ AvatarFallback: { className: 'h-full w-full' } }}
      fallback={
        <span className="relative block h-full w-full" aria-hidden>
          {icons.map(({ name, Icon }, index) => (
            <span key={name} className={itemClass((index - activeIndex + count) % count, count)}>
              <span className="block h-[60%] w-[60%]">
                <Icon size="100%" />
              </span>
            </span>
          ))}
        </span>
      }
    />
  );
};
