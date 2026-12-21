// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useRelativeTimeSince } from '@nemo/common/src/components/RelativeTime';
import { formatAbsoluteTimestamp } from '@nemo/common/src/components/RelativeTime/util';
import { Text } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

interface Props {
  /** ISO timestamp. */
  datetime: string;
}

/**
 * "5 min ago" at the end of a search result. Not `RelativeTime`: its focusable tooltip would put a
 * tab stop inside a listbox option, so the full date goes in `title` instead.
 */
export const ResourceTimestamp: FC<Props> = ({ datetime }) => {
  const relative = useRelativeTimeSince(datetime, true);
  return (
    <Text asChild kind="body/regular/xs" className="text-secondary tabular-nums whitespace-nowrap">
      <time dateTime={datetime} title={formatAbsoluteTimestamp(datetime)}>
        {relative}
      </time>
    </Text>
  );
};
