// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Link } from '@nemo/common/src/components/PrefetchLink';
import { getURNFromNamedEntityRef } from '@nemo/common/src/namedEntity';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Anchor, Stack, Text } from '@nvidia/foundations-react-core';
import { CUSTOMIZER_ENABLED } from '@studio/constants/environment';
import { canFineTuneModel } from '@studio/hooks/useModelCustomizationEligibility';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getNewCustomizationFormRoute } from '@studio/routes/utils';
import type { FC } from 'react';

export interface EmptyAdaptersProps {
  model: ModelEntity;
}

/** Why a model has no adapters, and how to train one when it can be. */
export const EmptyAdapters: FC<EmptyAdaptersProps> = ({ model }) => {
  // The job is created where the user is working, not where a catalog model lives.
  const workspace = useWorkspaceFromPath();
  const canFineTune = canFineTuneModel(model);

  return (
    <Stack align="center" gap="density-sm" className="px-density-xl py-density-3xl text-center">
      <Text kind="title/xs">
        {canFineTune ? 'No adapters yet' : "This model doesn't support adapters"}
      </Text>
      <Text kind="body/regular/md" className="max-w-prose text-secondary">
        {canFineTune ? (
          <>
            Adapters are created by LoRA fine-tuning.{' '}
            {CUSTOMIZER_ENABLED && (
              <Anchor kind="standalone" asChild>
                <Link
                  to={getNewCustomizationFormRoute(workspace, {
                    model: getURNFromNamedEntityRef(model),
                  })}
                >
                  Start fine-tuning
                </Link>
              </Anchor>
            )}
          </>
        ) : (
          'It has no base weights registered, so no adapters can be trained on it.'
        )}
      </Text>
    </Stack>
  );
};
