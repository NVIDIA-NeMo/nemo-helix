// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';

export type ModelPanelTab = ModelDetailTab.Details | ModelDetailTab.Chat;

const MODEL_PANEL_TABS: readonly ModelPanelTab[] = [ModelDetailTab.Details, ModelDetailTab.Chat];

export const MODEL_PANEL_DEFAULT_TAB: ModelPanelTab = ModelDetailTab.Details;

export const isModelPanelTab = (value: string | undefined): value is ModelPanelTab =>
  MODEL_PANEL_TABS.includes(value as ModelPanelTab);
