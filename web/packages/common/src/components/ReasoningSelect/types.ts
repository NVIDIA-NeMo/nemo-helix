// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ReasoningBudget } from '@nemo/sdk/generated/platform/schema';

/** The inference gateway's unified `reasoning` request field. */
export interface ReasoningSetting {
  enabled?: boolean;
  effort?: string;
  max_tokens?: number;
}

/** The reasoning settings a chat can offer; efforts exclude `none`, which Off covers. */
export interface ReasoningChoices {
  efforts: string[];
  canTurnOff: boolean;
  canTurnOn: boolean;
  budget?: ReasoningBudget;
}

export interface ReasoningSelectProps {
  /** Absent when the model's reasoning controls are unknown. */
  choices?: ReasoningChoices;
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
