// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The browser page, behind an object so tests can `vi.spyOn(browserPage, 'reload')` instead of
 * replacing `window.location`.
 */
export const browserPage = {
  reload: (): void => {
    window.location.reload();
  },
};
