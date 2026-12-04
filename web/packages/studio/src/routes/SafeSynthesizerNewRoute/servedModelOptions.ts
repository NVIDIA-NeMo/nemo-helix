// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getEntityReference } from '@nemo/common/src/namedEntity';
import type { ModelProvider } from '@nemo/sdk/generated/platform/schema';

export interface ServedModelOption {
  readonly key: string;
  readonly provider: string;
  readonly servedModelName: string;
}

export const servedModelOptions = (providers: readonly ModelProvider[]): ServedModelOption[] =>
  providers.flatMap((provider) => {
    const providerRef = getEntityReference(provider);
    return (provider.served_models ?? []).map(({ served_model_name }) => ({
      key: JSON.stringify([providerRef, served_model_name]),
      provider: providerRef,
      servedModelName: served_model_name,
    }));
  });
