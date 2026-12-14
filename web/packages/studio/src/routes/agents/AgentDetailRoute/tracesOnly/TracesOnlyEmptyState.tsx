// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { InfoCircle, Upload } from '@nemo/icons/icons';
import { Block, Button } from '@nvidia/foundations-react-core';
import { Empty } from '@studio/components/Empty';
import { TRACES_ONLY_COPY } from '@studio/routes/agents/AgentDetailRoute/tracesOnly/tracesOnly';
import type { FC } from 'react';

interface TracesOnlyEmptyStateProps {
  reason: string;
  onCompleteRegistration: () => void;
}

export const TracesOnlyEmptyState: FC<TracesOnlyEmptyStateProps> = ({
  reason,
  onCompleteRegistration,
}) => (
  <Block className="mx-auto max-w-xl" paddingY="12">
    <Empty
      icon={<InfoCircle className="size-12" aria-hidden />}
      title={TRACES_ONLY_COPY.emptyStateTitle}
      description={reason}
      slotAction={
        <Button color="brand" onClick={onCompleteRegistration}>
          <Upload aria-hidden />
          {TRACES_ONLY_COPY.ctaLabel}
        </Button>
      }
    />
  </Block>
);
