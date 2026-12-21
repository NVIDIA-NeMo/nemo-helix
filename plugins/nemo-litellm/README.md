<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# LiteLLM plugin

Supplies model metadata for models served through a LiteLLM proxy. It registers the `litellm` source under the `nemo.models.metadata_sources` entry point of the Models service's `model-metadata` controller.

No setup is needed to mark a ModelProvider as a LiteLLM proxy. For a provider that no other plugin source recognises, the source reads `GET {host_url}/model/info` with the provider's own API key. A provider that answers with LiteLLM's model table is read from it. Any other provider is left to the built-in source that reads `GET /v1/models`.

The table is read once per provider in a refresh pass, and only when one of the provider's models is due for a refresh. Only each entry's `model_info` is read. A model name that repeats, once per load-balanced deployment, is read from its first entry.

Fields it fills: capabilities (tool calling, reasoning, structured output, embedding, reranking), input and output modalities, context length, maximum output tokens, and reasoning effort levels.

Effort levels are filled only for a reasoning model that carries `supports_<level>_reasoning_effort` flags: `low`, `medium` and `high`, with each flag adding or removing its level. Any other model gets its levels and other reasoning controls from the built-in family table.

## Turning it off

Uninstall the plugin or leave `litellm` out of `NEMO_PLUGIN_MODEL_METADATA_SOURCES_ALLOWLIST`.
