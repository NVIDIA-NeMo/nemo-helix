// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { format as formatDate } from 'date-fns';

export function makeDateFormatter(format: string): (date: string) => string {
  return (date) => formatDate(new Date(date), format);
}

export const formatSimplifiedDateTime: (date: string) => string =
  makeDateFormatter('MM/dd/yyyy hh:mm a');
