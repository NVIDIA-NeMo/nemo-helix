// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Tabs of the model side panel, used when model details are off. Each is also its URL path
 * segment, so `details` and `chat` links keep working once the detail page takes over.
 */
export enum ModelPanelTab {
  Details = 'details',
  Chat = 'chat',
}

const MODEL_PANEL_TABS: readonly string[] = Object.values(ModelPanelTab);

export const MODEL_PANEL_DEFAULT_TAB = ModelPanelTab.Details;

export const isModelPanelTab = (value: string | undefined): value is ModelPanelTab =>
  value !== undefined && MODEL_PANEL_TABS.includes(value);
