// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Banner, CodeSnippet, Stack, Text } from '@nvidia/foundations-react-core';
import { IS_SELF_MANAGED_PLATFORM } from '@studio/constants/environment';
import type { FC } from 'react';

export const START_ALL_SERVICES_COMMAND =
  'nemo services run --service-group all --controller-group all';

interface ServicesDegradedBannerProps {
  isSelfManaged?: boolean;
}

export const ServicesDegradedBanner: FC<ServicesDegradedBannerProps> = ({
  isSelfManaged = IS_SELF_MANAGED_PLATFORM,
}) => (
  <Banner kind="inline" status="warning">
    <Stack gap="density-sm">
      <Text kind="label/semibold/sm">Some services are unavailable</Text>
      {isSelfManaged ? (
        <>
          <Text kind="body/regular/sm">
            Not every NeMo Helix service is running, so some counts can&apos;t be shown.
          </Text>
          <CodeSnippet
            value={START_ALL_SERVICES_COMMAND}
            language="bash"
            kind="block"
            className="w-full text-left"
            slotActions={
              <Text kind="body/regular/sm" color="secondary" className="mr-auto">
                Stop the running instance, start all services, then refresh this page:
              </Text>
            }
          />
        </>
      ) : (
        <Text kind="body/regular/sm">
          Some NeMo Helix services aren&apos;t responding, so some counts can&apos;t be shown.
          Contact your administrator.
        </Text>
      )}
    </Stack>
  </Banner>
);
