// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ExpandableMessage } from '@nemo/common/src/components/ExpandableMessage';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { type KeyValueGroupItemData, Stack } from '@nvidia/foundations-react-core';
import {
  getAdapterSpecFields,
  getModelFeatureFields,
  getModelSpecFields,
} from '@studio/routes/ModelDetailRoute/DetailsTab/fields';
import { DetailKVSection } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/DetailKVSection';
import { fieldsToRows } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/rows';
import { ValueTags } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/ValueTags';
import type { FC } from 'react';

export interface SpecificationsSectionProps {
  model: ModelEntity;
  adapter: Adapter | null;
}

const tagsRow = (label: string, values: string[] | undefined): KeyValueGroupItemData[] =>
  values?.length ? [{ slotLabel: label, slotValue: <ValueTags values={values} /> }] : [];

/** What the model or adapter is: its description, capabilities, size and features. */
export const SpecificationsSection: FC<SpecificationsSectionProps> = ({ model, adapter }) => {
  const description = (adapter ?? model).description;
  const capabilities = adapter ? [] : (model.metadata?.capabilities ?? []);

  const rows = adapter
    ? fieldsToRows(getAdapterSpecFields(adapter))
    : [
        ...fieldsToRows(getModelSpecFields(model)),
        ...tagsRow('Inputs', model.metadata?.input_modalities),
        ...tagsRow('Outputs', model.metadata?.output_modalities),
        ...fieldsToRows(getModelFeatureFields(model)),
      ];

  return (
    <DetailKVSection
      title="Specifications"
      rows={rows}
      slotStart={
        description || capabilities.length > 0 ? (
          <Stack gap="density-md">
            {description && (
              <ExpandableMessage
                message={description}
                characterLimit={180}
                attributes={{ Text: { kind: 'body/regular/md' } }}
              />
            )}
            {capabilities.length > 0 && <ValueTags values={capabilities} />}
          </Stack>
        ) : undefined
      }
    />
  );
};
