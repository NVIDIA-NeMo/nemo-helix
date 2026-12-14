// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelReasoning } from '@nemo/sdk/generated/platform/schema';

/** The inference gateway's unified `reasoning` request field. */
export interface ReasoningSetting {
  enabled?: boolean;
  effort?: string;
  max_tokens?: number;
}

export interface ReasoningSelectProps {
  /** The selected model's reasoning controls; absent when the model has none known. */
  controls?: ModelReasoning;
  loading?: boolean;
  value?: ReasoningSetting;
  onChange: (value: ReasoningSetting | undefined) => void;
  disabled?: boolean;
}

export interface ReasoningOption {
  value: string;
  label: string;
  setting?: ReasoningSetting;
}

export type ReasoningBudget = NonNullable<ModelReasoning['budget']>;
