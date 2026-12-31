// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import moment from 'moment';

export function makeDateFormatter(format: string) {
  return (date: string) => moment(date).format(format);
}

export const formatSimplifiedDateTime = makeDateFormatter('MM/DD/YYYY hh:mm A'); // 08/09/2017 03:43 PM

export function formatMultiCapitalize(str: string) {
  return str
    .toLowerCase()
    .replace(/[-_]/g, ' ')
    .replace(/\b\w/g, (l) => l.toUpperCase());
}
