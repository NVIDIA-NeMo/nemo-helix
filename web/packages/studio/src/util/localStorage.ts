// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

export const SIDE_NAV_OPEN_KEY = 'side-nav-open';
// Keep the legacy values so existing users retain their active session and panel preferences.
export const ASSISTANT_ACTIVE_SESSION_KEY_PREFIX = 'claude-code-active-session';
export const ASSISTANT_HISTORY_OPEN_KEY = 'claude-code-history-open';
export const ASSISTANT_OPEN_FLOATING_PANEL_KEY = 'claude-code-open-floating-panel';
export const HELIX_ASSISTANT_POSITION_KEY = 'helix-assistant-position';
export const WORKSPACE_DROPDOWN_RECENT_KEY = 'workspace-dropdown-recent';
export const UI_THEME = 'ui-theme';
export const SELECTED_WORKSPACE_KEY = 'selected-workspace';
export const TOUR_SEEN_KEY = 'tour-seen';
export const NAV_ACCORDION_STATE_KEY = 'nav-accordion-state';
export const SINGLE_KEY_SHORTCUTS_KEY = 'single-key-shortcuts-enabled';
export const SHORTCUT_OVERRIDES_KEY = 'shortcut-overrides';
export const COMMAND_PALETTE_RECENTS_KEY_PREFIX = 'command-palette-recents';
export const DASHBOARD_QUICKSTART_DISMISSED_KEY_PREFIX = 'dashboard-quickstart-dismissed';
// Feature-flag override layer, written by the in-app override panel. Clearing
// this key by hand is the recovery path if an override breaks the app's render.
export const FEATURE_FLAG_OVERRIDES_KEY = 'feature-flag-overrides';
