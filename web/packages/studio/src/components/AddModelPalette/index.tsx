// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelSelection } from '@nemo/common/src/components/ModelSelectV2/types';
import { WorkspaceModelSelect } from '@nemo/common/src/components/ModelSelectV2/WorkspaceModelSelect';
import { Cpu } from '@nemo/icons/icons';
import {
  Flex,
  RadioGroupInput,
  RadioGroupItem,
  RadioGroupRoot,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import { CardIconBadge } from '@studio/components/common/SelectableCard';
import {
  type BuilderModel,
  providerForSelection,
} from '@studio/routes/DataDesignerJobBuildRoute/models';
import type { FC } from 'react';

export interface AddModelPaletteProps {
  models: BuilderModel[];
  selectedId?: string | null;
  workspace: string;
  onAddModel: (selection: ModelSelection, provider: string) => void;
  onSelectModel: (id: string) => void;
  className?: string;
}
export const AddModelPalette: FC<AddModelPaletteProps> = ({
  models,
  selectedId,
  workspace,
  onAddModel,
  onSelectModel,
  className,
}) => (
  <Stack gap="density-lg" className={`flex h-full min-h-0 flex-col ${className ?? ''}`}>
    <Stack gap="density-xxs" className="shrink-0">
      <Text kind="body/bold/md">Models</Text>
      <Text kind="body/regular/xs" className="text-secondary">
        Referenced by LLM columns via their model alias
      </Text>
    </Stack>

    <div className="shrink-0">
      <WorkspaceModelSelect
        workspace={workspace}
        value={null}
        onValueChange={(selection) => onAddModel(selection, providerForSelection(selection))}
        placeholder="Add a model"
        fullWidth
        dropdownSide="bottom"
        aria-label="Add a model"
      />
    </div>

    <Stack gap="1.5" className="min-h-0 flex-1 overflow-y-auto">
      {models.length === 0 ? (
        <Text kind="body/regular/sm" className="text-secondary">
          No models yet. Add one to reference it from an LLM column.
        </Text>
      ) : (
        <RadioGroupRoot
          kind="tile"
          name="data-designer-models"
          aria-label="Models"
          value={selectedId ?? ''}
          onValueChange={onSelectModel}
          className="nv-density-compact gap-1.5"
        >
          {models.map((model) => (
            <RadioGroupItem key={model.id}>
              <RadioGroupInput value={model.id} showIndicator={false} />
              <Flex gap="density-md" align="start" className="min-w-0 flex-1">
                <CardIconBadge>
                  <Cpu size="15" className="text-accent-teal" aria-hidden />
                </CardIconBadge>
                <Stack gap="density-xxs" className="min-w-0">
                  <Text kind="body/semibold/sm">{model.alias || 'Untitled model'}</Text>
                  <Text kind="body/regular/xs" color="secondary">
                    {model.model || 'No model set'}
                  </Text>
                </Stack>
              </Flex>
            </RadioGroupItem>
          ))}
        </RadioGroupRoot>
      )}
    </Stack>
  </Stack>
);
