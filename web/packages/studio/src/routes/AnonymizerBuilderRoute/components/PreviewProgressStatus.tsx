// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useLiveSeconds } from '@nemo/common/src/hooks/useLiveSeconds';
import { formatTimeInSeconds } from '@nemo/common/src/utils/date';
import { Flex, Stack, Text } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

interface PreviewProgressStatusProps {
  readonly startedAt: Date | undefined;
  readonly stage: string | undefined;
  readonly progressMessage: string | undefined;
}

export const PreviewProgressStatus: FC<PreviewProgressStatusProps> = ({
  startedAt,
  stage,
  progressMessage,
}) => {
  const elapsedSeconds = useLiveSeconds({ startDate: startedAt });

  return (
    <Stack gap="density-xs">
      <Flex align="center" gap="density-md" justify="between">
        <Text kind="label/bold/md">{stage ?? 'Starting preview…'}</Text>
        <Text className="text-secondary" kind="body/regular/sm">
          {formatTimeInSeconds(elapsedSeconds) || '0s'}
        </Text>
      </Flex>
      {progressMessage ? (
        <Text className="text-secondary" kind="body/regular/sm">
          {progressMessage}
        </Text>
      ) : null}
    </Stack>
  );
};
