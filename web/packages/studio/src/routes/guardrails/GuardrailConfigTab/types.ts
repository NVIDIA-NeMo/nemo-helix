// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { RailsConfigData } from '@nemo/sdk/generated/platform/schema';

/** A provider key under `rails.config.*` (e.g. `content_safety`, `gliner`). */
export type DetectorKey = keyof RailsConfigData;

/** A lifecycle stage in the guardrail pipeline, in execution order. */
export type StageKey =
  | 'input'
  | 'dialog'
  | 'retrieval'
  | 'output'
  | 'tool_call'
  | 'tool_result'
  | 'actions';

/** A stage a detector can run at (the flow-bearing subset of {@link StageKey}). */
export type Scope = 'input' | 'output' | 'retrieval' | 'tool_call' | 'tool_result';

/** A single label/value row rendered in a definition list. */
export interface Field {
  label: string;
  value: string;
}
