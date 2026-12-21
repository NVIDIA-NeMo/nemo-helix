<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Models Service

The Models service is the source of truth for model-related platform resources. It manages model entities, adapters, deployment configs, deployments, and model providers, and exposes the APIs that other services use to resolve what models exist, how they should be deployed, and which backend or provider can serve them.

The service also owns model-controller configuration for deployment reconciliation. Controller backends are selected from platform runtime configuration, with Docker, Kubernetes NIM Operator, or no-op backends available depending on the environment.

Keep endpoint details in the router modules and generated OpenAPI output, not duplicated here.

## Reauthorize an existing provider key

When auth is enabled, Models and the Inference Gateway read a provider's Secret on behalf of the account that authorized it. The account needs to retain Secret read access in the provider's workspace. Inference callers need permission to run the model.

When upgrading a platform, list the model providers in each workspace. For providers with an `api_key_secret_name`, save the provider configuration again after the updated Models service is online. Use an account that can update the provider and read its Secret. Keep the configured endpoint, Secret reference, and other settings you want to retain. This records the authorization and preserves the original creator. Finish these updates before switching inference traffic to the updated gateway.

The gateway returns HTTP 424 if a stored provider lacks a verifiable authorization. Legacy providers qualify for automatic lookup only while their original entity version and creator can be verified and their Secret predates the provider. A routine provider status update can make the original entity version unavailable. Reauthorize a provider after deleting and recreating its Secret under the same name. Updating a Secret's value in place keeps its authorization.

The gateway refreshes keys before they expire. If the Secret TTL is set to zero, the gateway reads the key each cycle and allows reuse for at most one configured model cache refresh interval. A failed Secret refresh evicts the old key immediately.
