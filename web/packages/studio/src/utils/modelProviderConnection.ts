// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelProvider } from '@nemo/sdk/generated/platform/schema';

export function isHTTPModelProvider(provider: ModelProvider): boolean {
  return !provider.backend_type || provider.backend_type === 'generic_http';
}

/** Read the canonical HTTP connection as a whole; only legacy records use flat fields. */
export function modelProviderConnection(
  provider: ModelProvider
): Pick<ModelProvider, 'host_url' | 'api_key_secret_name' | 'auth_header_format'> {
  if (!isHTTPModelProvider(provider)) {
    return {};
  }
  const config = provider.backend_config;
  if (config && 'host_url' in config) {
    return config;
  }
  return {
    host_url: provider.host_url,
    api_key_secret_name: provider.api_key_secret_name,
    auth_header_format: provider.auth_header_format,
  };
}
