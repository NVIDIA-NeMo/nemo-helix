// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { OpenExternal } from '@nemo/icons/icons';
import { Button, Flex, Stack, Text } from '@nvidia/foundations-react-core';
import type { IntroProps } from '@studio/components/Layouts/CreatePageLayout/types';
import type { FC } from 'react';

/** Title, one-line pitch and a row of small links (tutorials, docs) above the ways in. */
export const Intro: FC<IntroProps> = ({ title, description, actions = [] }) => (
  <Stack gap="density-md">
    <Stack gap="density-xs">
      <Text kind="title/sm" className="font-bold">
        {title}
      </Text>
      <Text kind="body/regular/md" className="text-secondary">
        {description}
      </Text>
    </Stack>
    {actions.length > 0 ? (
      <Flex gap="2" wrap="wrap">
        {actions.map((action) => (
          <Button
            key={action.label}
            asChild
            kind={action.primary ? 'primary' : 'secondary'}
            color="neutral"
            size="medium"
          >
            <a href={action.href} target="_blank" rel="noreferrer">
              {action.label}
              <OpenExternal size="16" aria-hidden />
            </a>
          </Button>
        ))}
      </Flex>
    ) : null}
  </Stack>
);
