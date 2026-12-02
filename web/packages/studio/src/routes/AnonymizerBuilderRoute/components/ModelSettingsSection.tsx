// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ControlledSearchableSelect } from '@nemo/common/src/components/form/ControlledSearchableSelect';
import { Divider, Stack, Text } from '@nvidia/foundations-react-core';
import { RoleModelSelect } from '@studio/routes/AnonymizerBuilderRoute/components/RoleModelSelect';
import {
  activeRolesForStrategy,
  DETECTOR_GROUP_LABELS,
  DETECTOR_MODEL_HINT,
  DETECTOR_ROLE,
  ROLE_LABELS,
} from '@studio/routes/AnonymizerBuilderRoute/constants';
import type { AnonymizerFormData } from '@studio/routes/AnonymizerBuilderRoute/schema';
import { useAnonymizerModels } from '@studio/routes/AnonymizerBuilderRoute/useAnonymizerModels';
import { detectorOptions } from '@studio/routes/AnonymizerBuilderRoute/utils';
import { useMemo, type FC } from 'react';
import { useFormContext, useWatch } from 'react-hook-form';

// The entity detector keeps a plain select: its built-in GLiNER2 option is not a model.
export const ModelSettingsSection: FC = () => {
  const { control } = useFormContext<AnonymizerFormData>();
  const strategy = useWatch({ control, name: 'strategy' });

  const roles = useMemo(() => activeRolesForStrategy(strategy), [strategy]);
  const { models, items, isLoading, applyModel } = useAnonymizerModels();

  const detectorItems = useMemo(() => detectorOptions(items, models), [items, models]);
  const servedModelIds = useMemo(() => new Set(models.map((model) => model.id)), [models]);

  return (
    <Stack gap="density-2xl">
      {roles.map((role, index) => (
        <Stack key={role} gap="density-lg" data-testid={`role-settings-${role}`}>
          {index > 0 ? <Divider orientation="horizontal" width="small" /> : null}
          <Text kind="label/bold/lg">{ROLE_LABELS[role] ?? role}</Text>
          {role === DETECTOR_ROLE ? (
            <ControlledSearchableSelect
              aria-label={ROLE_LABELS[role] ?? role}
              options={detectorItems}
              groupLabels={DETECTOR_GROUP_LABELS}
              isLoading={isLoading}
              triggerPlaceholder="Select a model"
              searchPlaceholder="Search models..."
              emptyMessage={isLoading ? 'Loading models...' : 'No models in this workspace.'}
              onChange={(value) => applyModel(role, value)}
              useControllerProps={{
                name: `roleModels.${role}.modelId`,
                control,
              }}
              formFieldProps={{
                slotLabel: 'Model',
                required: true,
                slotInfo: DETECTOR_MODEL_HINT,
              }}
            />
          ) : (
            <RoleModelSelect
              role={role}
              servedModelIds={servedModelIds}
              providersLoading={isLoading}
              applyModel={applyModel}
            />
          )}
        </Stack>
      ))}
    </Stack>
  );
};
