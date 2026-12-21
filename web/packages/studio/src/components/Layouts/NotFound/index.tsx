// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Link } from '@nemo/common/src/components/PrefetchLink';
import { IconError } from '@nemo/icons/icons';
import { Button, Flex, Stack, Text } from '@nvidia/foundations-react-core';
import { useHomeWorkspace } from '@studio/hooks/useHomeWorkspace';
import { getWorkspaceDetailsDefaultRoute } from '@studio/routes/utils';
import type { FC } from 'react';
import { useNavigate } from 'react-router';

interface Props {
  header?: string;
  subheader?: string;
  message?: string;
}

/**
 * A generic Not Found message with Home and Back buttons in a full height container. It's most likely
 * only going to be used in the router's `defaultNotFoundComponent`, but it could be reused
 * for any route's `notFoundComponent`.
 */
export const NotFound: FC<Props> = ({
  header = '404 Error',
  subheader = "Even AI can't find this page!",
  message = "If you're logged in, this might be a permissions issue. Check with your Org or Team Admin. Otherwise, you can go back to your previous screen or return home.",
}) => {
  const navigate = useNavigate();
  const homeRoute = getWorkspaceDetailsDefaultRoute(useHomeWorkspace());

  return (
    <Stack className="h-full justify-center mx-auto max-w-[640px]" gap="density-md">
      <IconError className="size-16 stroke-2" color="var(--text-color-feedback-danger)" />
      <Text kind="display/xl">{header}</Text>
      <Text kind="title/lg">{subheader}</Text>
      <Text lineHeight="150">{message}</Text>
      <Flex gap="density-sm">
        <Button asChild color="brand">
          <Link to={homeRoute}>Go Home</Link>
        </Button>
        <Button onClick={() => navigate(-1)} kind="secondary">
          Go Back
        </Button>
      </Flex>
    </Stack>
  );
};
