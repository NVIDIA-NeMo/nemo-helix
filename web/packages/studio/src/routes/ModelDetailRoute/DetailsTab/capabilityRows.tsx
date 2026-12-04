// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Chips } from '@studio/routes/ModelDetailRoute/DetailsTab/CapabilitiesSection';
import type { DetailRow } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/rows';

/** The content types the model takes and produces, and its output limit, as rows. */
export const getCapabilityRows = (model: ModelEntity): DetailRow[] => {
  const metadata = model.metadata;
  return [
    ...(metadata?.input_modalities?.length
      ? [{ label: 'Inputs', value: <Chips values={metadata.input_modalities} /> }]
      : []),
    ...(metadata?.output_modalities?.length
      ? [{ label: 'Outputs', value: <Chips values={metadata.output_modalities} /> }]
      : []),
    ...(metadata?.max_output_tokens
      ? [{ label: 'Max Output', value: `${metadata.max_output_tokens.toLocaleString()} tokens` }]
      : []),
  ];
};
