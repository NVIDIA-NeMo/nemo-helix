// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isBaseModel } from '@nemo/common/src/utils/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Block, Flex, Stack } from '@nvidia/foundations-react-core';
import { ModelChatCodePanel } from '@studio/components/ModelChatCodePanel';
import type { ModelLineage } from '@studio/hooks/useModelLineage';
import {
  getArchitectureFields,
  getFinetuningFields,
} from '@studio/routes/ModelDetailRoute/DetailsTab/fields';
import { InferenceSection } from '@studio/routes/ModelDetailRoute/DetailsTab/InferenceSection';
import { DetailKVSection } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/DetailKVSection';
import { fieldsToRows } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/rows';
import { LineageSection } from '@studio/routes/ModelDetailRoute/DetailsTab/LineageSection';
import { SpecificationsSection } from '@studio/routes/ModelDetailRoute/DetailsTab/SpecificationsSection';
import type { CustomizationJob } from '@studio/util/customizationBackend';
import type { FC } from 'react';

export interface DetailsTabProps {
  model: ModelEntity;
  adapter: Adapter | null;
  lineage: ModelLineage;
  /** The training job, once fetched, for its status and start time. */
  jobRecord?: CustomizationJob;
}

/**
 * Key-value sections on the left, with one chat on the right that stays in view while the page
 * scrolls. The scrolling parent must be a size container: the chat is as tall as its viewport.
 */
export const DetailsTab: FC<DetailsTabProps> = ({ model, adapter, lineage, jobRecord }) => (
  <Flex gap="density-2xl" className="w-full flex-col lg:flex-row lg:items-start">
    <Stack
      gap="0"
      // Hairlines separate the sections, not the rows within them.
      className="shrink-0 divide-y divide-base lg:w-90 [&>*]:py-density-xl [&>*:first-child]:pt-0"
    >
      <SpecificationsSection model={model} adapter={adapter} />
      <InferenceSection model={model} />
      <LineageSection model={model} adapter={adapter} lineage={lineage} jobRecord={jobRecord} />
      {!adapter && isBaseModel(model) && (
        <DetailKVSection
          title="Fine-tuning"
          collapsible
          rows={fieldsToRows(getFinetuningFields(model))}
        />
      )}
      {!adapter && model.spec && (
        <DetailKVSection
          title="Architecture"
          collapsible
          rows={fieldsToRows(getArchitectureFields(model.spec))}
        />
      )}
    </Stack>
    <Block className="h-[100cqh] min-w-0 flex-1 overflow-hidden rounded-xl border border-base bg-surface-raised lg:sticky lg:top-0">
      <ModelChatCodePanel
        // The chat starts over on another model or adapter.
        key={`${model.workspace}/${model.name}:${adapter?.name ?? ''}`}
        model={model}
        adapter={adapter}
      />
    </Block>
  </Flex>
);
