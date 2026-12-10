// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Flex, Spinner, Text } from '@nvidia/foundations-react-core';
import type { ReactNode } from 'react';

export function MediaPreviewState({
  loadingLabel,
  error,
  children,
}: {
  loadingLabel?: string;
  error?: string;
  children?: ReactNode;
}) {
  let content = children ?? <Text>No content available</Text>;
  if (loadingLabel) {
    content = <Spinner size="medium" aria-label={loadingLabel} />;
  } else if (error !== undefined) {
    content = <Text className="text-danger-base">{error}</Text>;
  }
  return (
    <Flex align="center" justify="center" className="h-full">
      {content}
    </Flex>
  );
}
