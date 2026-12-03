// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelProvider } from '@nemo/sdk/generated/platform/schema';
import { ModelProviderStatus } from '@nemo/sdk/generated/platform/schema/ModelProviderStatus';
import { providerQueryOptions } from '@studio/hooks/useServedModel';

const refetchInterval = (data?: unknown) =>
  providerQueryOptions('default/build', ['default/llama']).refetchInterval({
    state: { data: data as ModelProvider | undefined },
  });

const serving = (status: ModelProviderStatus, model_entity_id = 'default/llama') => ({
  workspace: 'default',
  name: 'build',
  status,
  served_models: [{ model_entity_id }],
});

describe('providerQueryOptions', () => {
  it.each([ModelProviderStatus.ERROR, ModelProviderStatus.PENDING])(
    'polls a provider serving the model while it is %s',
    (status) => {
      expect(refetchInterval(serving(status))).toBe(15_000);
    }
  );

  it.each([ModelProviderStatus.READY, ModelProviderStatus.UNKNOWN])(
    'does not poll a provider that is %s',
    (status) => {
      expect(refetchInterval(serving(status))).toBe(false);
    }
  );

  it('polls a starting provider that does not list the model yet', () => {
    expect(refetchInterval({ ...serving(ModelProviderStatus.PENDING), served_models: [] })).toBe(
      15_000
    );
  });

  it('does not poll a failing provider that does not serve the model', () => {
    expect(refetchInterval(serving(ModelProviderStatus.ERROR, 'default/other'))).toBe(false);
  });

  it('does not poll a provider that failed to load', () => {
    expect(refetchInterval(undefined)).toBe(false);
  });
});
