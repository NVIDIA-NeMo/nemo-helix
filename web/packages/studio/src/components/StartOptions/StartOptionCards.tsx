// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  Badge,
  Block,
  Flex,
  RadioGroupInput,
  RadioGroupItem,
  RadioGroupRoot,
  Stack,
  Text,
  Tooltip,
} from '@nvidia/foundations-react-core';
import { TILE_DESCRIPTION_KIND, TILE_LABEL_KIND } from '@studio/components/StartOptions/tile';
import type { StartOptionCardsProps } from '@studio/components/StartOptions/types';
import type { FC } from 'react';

/** KUI names the group from a wrapping FormField only, and the design draws no prompt. */
const GROUP_LABEL = 'How do you want to start?';

/** The stacked "How do you want to start?" cards, one per way in. */
export const StartOptionCards: FC<StartOptionCardsProps> = ({
  options,
  value,
  onChange,
  disabled = false,
}) => (
  <RadioGroupRoot
    kind="tile"
    name="start-option"
    aria-label={GROUP_LABEL}
    value={value ?? ''}
    onValueChange={onChange}
    disabled={disabled}
    className="nv-density-compact"
  >
    <Stack gap="density-md">
      {options.map((option) => {
        const card = (
          <RadioGroupItem key={option.id}>
            <RadioGroupInput
              value={option.id}
              showIndicator={false}
              disabled={disabled || !option.enabled}
            />
            <Flex gap="density-md" align="start" className="flex-1">
              <option.icon size="16" aria-hidden className="mt-0.5 shrink-0" />
              <Stack gap="density-xxs" className="flex-1">
                <Flex align="center" gap="density-md">
                  <Text kind={TILE_LABEL_KIND}>{option.title}</Text>
                  {option.tag && (
                    <Badge
                      kind={option.tag.kind}
                      color={option.tag.color}
                      size="medium"
                      className="ml-auto"
                    >
                      {option.tag.label}
                    </Badge>
                  )}
                </Flex>
                <Text kind={TILE_DESCRIPTION_KIND} color="secondary">
                  {option.description}
                </Text>
              </Stack>
            </Flex>
          </RadioGroupItem>
        );
        if (option.enabled || !option.disabledReason) {
          return card;
        }
        return (
          <Tooltip key={option.id} slotContent={option.disabledReason}>
            <Block tabIndex={0} className="w-full">
              {card}
            </Block>
          </Tooltip>
        );
      })}
    </Stack>
  </RadioGroupRoot>
);
