<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Models Service

The Models service is the source of truth for model-related platform resources. It manages model entities, adapters, deployment configs, deployments, and model providers, and exposes the APIs that other services use to resolve what models exist, how they should be deployed, and which backend or provider can serve them.

The service also owns model-controller configuration for deployment reconciliation. Controller backends are selected from platform runtime configuration, with Docker, Kubernetes NIM Operator, or no-op backends available depending on the environment.

Keep endpoint details in the router modules and generated OpenAPI output, not duplicated here.

## Provider Secret access

Only the Models service can create, update or delete model provider records through the Entities API. Use the Models API to manage providers.

When authentication is enabled, Models and the Inference Gateway read a provider's Secret on behalf of the account that authorized it. That account needs current Secret read access in the provider's workspace. Inference callers need permission to run the model.

For existing providers without a separate authorization record, the services use the protected identity saved with the provider. Discovery and status updates preserve that identity.

When an account saves a keyed provider, Models binds its authorization to the Secret ID, endpoint and authentication header format.

Updating a Secret's value in place preserves its ID. Deleting and recreating it under the same name does not. The gateway returns HTTP 424 if it cannot verify the provider's credential.

The gateway refreshes keys before they expire. If the Secret TTL is set to zero, the gateway reads the key each cycle and allows reuse for at most one configured model cache refresh interval. A failed Secret refresh evicts the old key immediately.
