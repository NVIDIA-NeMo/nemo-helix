// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { pluginPath } from "./paths";
import type { PluginCommand } from "./types";

/**
 * Optional: entries for Studio's command palette. Studio navigates to `href`;
 * to run an action, link to a page that performs it on arrival, as Overview
 * does for `?action=notify`.
 */
export const commands = (workspaceId: string): PluginCommand[] => [
  {
    id: "send-test-notification",
    label: "Send a test notification from the example plugin",
    keywords: ["example", "toast", "notify"],
    href: `${pluginPath(workspaceId, "overview")}?action=notify`,
  },
];
