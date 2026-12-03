// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { bedrockProvider, httpProvider } from '@studio/mocks/modelProviders';
import {
  isHTTPModelProvider,
  modelProviderConnection,
} from '@studio/utils/modelProviderConnection';

const connection = {
  host_url: 'https://api.example.com/v1',
  api_key_secret_name: 'http-secret',
  auth_header_format: 'X-Key: <auth_secret>',
};

describe('modelProviderConnection', () => {
  it.each([undefined, null])('reads legacy HTTP fields when config is %s', (backend_config) => {
    const provider = httpProvider({ ...connection, backend_config });
    expect(isHTTPModelProvider(provider)).toBe(true);
    expect(modelProviderConnection(provider)).toEqual(connection);
  });

  it('reads nested HTTP fields without legacy mirrors', () => {
    const provider = httpProvider({
      host_url: null,
      backend_type: 'generic_http',
      backend_config: connection,
    });
    expect(isHTTPModelProvider(provider)).toBe(true);
    expect(modelProviderConnection(provider)).toEqual(connection);
  });

  it('does not fill missing canonical settings from legacy mirrors', () => {
    const provider = httpProvider({
      ...connection,
      backend_type: 'generic_http',
      backend_config: { host_url: 'https://nested.example/v1' },
    });
    expect(modelProviderConnection(provider)).toEqual({ host_url: 'https://nested.example/v1' });
  });

  it.each(['aws_bedrock_runtime', 'aws_bedrock_mantle'] as const)(
    'does not treat %s settings as an HTTP connection',
    (backend_type) => {
      const provider = bedrockProvider({
        ...connection,
        backend_type,
        backend_config: { region: 'us-east-1', endpoint_url: 'https://private.example' },
      });
      expect(isHTTPModelProvider(provider)).toBe(false);
      expect(modelProviderConnection(provider)).toEqual({});
    }
  );
});
