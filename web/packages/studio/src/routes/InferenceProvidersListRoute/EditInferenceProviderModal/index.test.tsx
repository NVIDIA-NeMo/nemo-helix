// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { bedrockProvider, httpProvider } from '@studio/mocks/modelProviders';
import { server } from '@studio/mocks/node';
import { EditInferenceProviderModal } from '@studio/routes/InferenceProvidersListRoute/EditInferenceProviderModal';
import { render, screen } from '@studio/tests/util/render';
import { waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const connection = {
  host_url: 'https://old.example/v1',
  api_key_secret_name: 'existing-secret',
  auth_header_format: 'X-Key: <auth_secret>',
};

it.each([
  ['legacy', { ...connection }],
  ['nested', { host_url: null, backend_type: 'generic_http', backend_config: connection }],
  ['mirrored', { ...connection, backend_type: 'generic_http', backend_config: connection }],
] as const)(
  'edits %s settings using only nested configuration and preserves other settings',
  async (_representation, overrides) => {
    const provider = httpProvider({
      ...overrides,
      description: 'Keep this description',
      project: 'projects/my-project',
      calls_back_as_caller: true,
      enabled_models: ['model-a'],
      default_extra_body: { temperature: 0.5 },
      default_extra_headers: { 'X-Default': 'value' },
      required_extra_body: { stream: true },
      request_path_rewrite_rules: { default_prefix: '/custom/v1', model_prefix_overrides: [] },
      required_extra_headers: { 'X-Required': 'value' },
      model_deployment_id: `${DEFAULT_WORKSPACE}/deployment`,
      status: 'READY',
      status_message: 'Connected',
    });
    let submitted: unknown;
    server.use(
      http.put(
        `${PLATFORM_BASE_URL}/apis/models/v2/workspaces/${DEFAULT_WORKSPACE}/providers/${provider.name}`,
        async ({ request }) => {
          submitted = await request.json();
          return HttpResponse.json(provider);
        }
      )
    );
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(
      <EditInferenceProviderModal
        workspace={DEFAULT_WORKSPACE}
        provider={provider}
        open
        onClose={onClose}
      />
    );
    const host = await screen.findByRole('textbox', { name: 'Host URL' });
    expect(host).toHaveValue(connection.host_url);
    expect(screen.getByRole('combobox', { name: /api key secret/i })).toHaveTextContent(
      connection.api_key_secret_name
    );
    await user.clear(host);
    await user.type(host, 'https://new.example/v1');
    await user.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => {
      expect(submitted).toEqual({
        backend_type: 'generic_http',
        backend_config: { ...connection, host_url: 'https://new.example/v1' },
        description: provider.description,
        project: provider.project,
        calls_back_as_caller: true,
        enabled_models: provider.enabled_models,
        default_extra_body: provider.default_extra_body,
        default_extra_headers: provider.default_extra_headers,
        required_extra_body: provider.required_extra_body,
        request_path_rewrite_rules: provider.request_path_rewrite_rules,
        required_extra_headers: provider.required_extra_headers,
        model_deployment_id: provider.model_deployment_id,
      });
    });
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  }
);

it('clears a mirrored secret without resubmitting the legacy value', async () => {
  const provider = httpProvider({
    ...connection,
    backend_type: 'generic_http',
    backend_config: connection,
  });
  let submitted: unknown;
  server.use(
    http.put(
      `${PLATFORM_BASE_URL}/apis/models/v2/workspaces/${DEFAULT_WORKSPACE}/providers/${provider.name}`,
      async ({ request }) => {
        submitted = await request.json();
        return HttpResponse.json(provider);
      }
    )
  );
  const user = userEvent.setup();
  render(
    <EditInferenceProviderModal
      workspace={DEFAULT_WORKSPACE}
      provider={provider}
      open
      onClose={vi.fn()}
    />
  );
  await user.click(await screen.findByRole('combobox', { name: /api key secret/i }));
  await user.click(await screen.findByRole('option', { name: 'None' }));
  await user.click(screen.getByRole('button', { name: 'Save' }));
  await waitFor(() => {
    expect(submitted).toEqual({
      backend_type: 'generic_http',
      backend_config: {
        host_url: connection.host_url,
        auth_header_format: connection.auth_header_format,
      },
    });
  });
});

it.each(['aws_bedrock_runtime', 'aws_bedrock_mantle'] as const)(
  'does not render an HTTP edit form for %s',
  (backend_type) => {
    const submitted = vi.fn();
    server.use(
      http.put(`${PLATFORM_BASE_URL}/apis/models/v2/workspaces/:workspace/providers/:name`, () => {
        submitted();
        return HttpResponse.json({});
      })
    );
    render(
      <EditInferenceProviderModal
        workspace={DEFAULT_WORKSPACE}
        provider={bedrockProvider({ backend_type })}
        open
        onClose={vi.fn()}
      />
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: 'Host URL' })).not.toBeInTheDocument();
    expect(screen.queryByRole('combobox', { name: /api key secret/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/Manage AWS/)).not.toBeInTheDocument();
    expect(submitted).not.toHaveBeenCalled();
  }
);
