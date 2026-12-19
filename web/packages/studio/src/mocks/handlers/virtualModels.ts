// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { VirtualModel } from '@nemo/sdk/generated/platform/schema';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { http, HttpResponse } from 'msw';

export const VIRTUAL_MODEL_URL = `${PLATFORM_BASE_URL}/apis/inference-gateway/v2/workspaces/:workspace/virtual-models/:name`;

/** Serves one VirtualModel for every name; without one, a passthrough to the model of the same name. */
export const getVirtualModelHandler = (virtualModel?: Partial<VirtualModel>) =>
  http.get<{ workspace: string; name: string }>(VIRTUAL_MODEL_URL, ({ params }) =>
    HttpResponse.json({
      workspace: params.workspace,
      name: params.name,
      default_model_entity: `${params.workspace}/${params.name}`,
      ...virtualModel,
    })
  );

export const virtualModelsHandlers = [getVirtualModelHandler()];
