// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { CopyableValue } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/CopyableValue';
import { DetailKVSection } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/DetailKVSection';
import type { DetailRow } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/rows';
import type { FC } from 'react';

export interface InferenceSectionProps {
  model: ModelEntity;
}

/** The external endpoint the model is served from; renders nothing when it has none. */
export const InferenceSection: FC<InferenceSectionProps> = ({ model }) => {
  const { url, model_id: modelId } = model.api_endpoint ?? {};
  const rows: DetailRow[] = [
    ...(url
      ? [
          {
            label: 'API Endpoint',
            value: <CopyableValue value={url} label="API endpoint" />,
          },
        ]
      : []),
    ...(modelId
      ? [{ label: 'Model ID', value: <CopyableValue value={modelId} label="model ID" /> }]
      : []),
  ];

  return <DetailKVSection title="Inference" rows={rows} />;
};
