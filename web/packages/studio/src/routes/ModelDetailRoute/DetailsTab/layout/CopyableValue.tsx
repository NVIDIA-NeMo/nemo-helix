// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CopyButton } from '@nemo/common/src/components/CopyButton';
import { MiddleTruncatedText } from '@nemo/common/src/components/MiddleTruncatedText';
import { CodeSnippetRoot, Flex } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

/**
 * A long value as inline code, cut from the middle to fit its row, with the whole value on hover
 * and a copy button. An inline code snippet has no copy button of its own.
 */
export const CopyableValue: FC<{ value: string; label: string }> = ({ value, label }) => (
  <Flex align="center" gap="density-xs" className="w-full min-w-0">
    <CodeSnippetRoot kind="inline" className="block min-w-0 flex-1 font-mono" title={value}>
      <MiddleTruncatedText text={value} />
    </CodeSnippetRoot>
    <CopyButton text={value} kind="tertiary" color="neutral" aria-label={`Copy ${label}`} />
  </Flex>
);
