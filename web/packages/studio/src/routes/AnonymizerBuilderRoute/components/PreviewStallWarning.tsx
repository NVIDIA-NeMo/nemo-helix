// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useLiveSeconds } from '@nemo/common/src/hooks/useLiveSeconds';
import { formatTimeInSeconds } from '@nemo/common/src/utils/date';
import { Banner } from '@nvidia/foundations-react-core';
import { PREVIEW_STALL_WARNING_SECONDS } from '@studio/routes/AnonymizerBuilderRoute/constants';
import type { FC } from 'react';

interface PreviewStallWarningProps {
  readonly lastActivityAt: Date | undefined;
}

export const PreviewStallWarning: FC<PreviewStallWarningProps> = ({ lastActivityAt }) => {
  const quietSeconds = useLiveSeconds({ startDate: lastActivityAt });

  if (quietSeconds === undefined || quietSeconds < PREVIEW_STALL_WARNING_SECONDS) {
    return null;
  }

  return (
    <Banner kind="inline" status="warning">
      No progress for {formatTimeInSeconds(quietSeconds)}. The model may be slow or stuck. Keep
      waiting, or stop the preview and check the model settings.
    </Banner>
  );
};
