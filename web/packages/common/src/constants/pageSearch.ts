// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Marks the wrapper around a page's primary search field. Studio's `/` shortcut focuses the first
 * input inside one, so a page opts in by rendering its search inside `[data-page-search]`.
 */
export const PAGE_SEARCH_ATTRIBUTE = 'data-page-search';

export const PAGE_SEARCH_INPUT_SELECTOR = `[${PAGE_SEARCH_ATTRIBUTE}] input`;
