// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import {
  type DetailField,
  hasDetailValue,
} from '@studio/routes/ModelDetailRoute/DetailsTab/fields';
import { formatMaybe } from '@studio/util/intakeTelemetry';
import type { ReactNode } from 'react';

export interface DetailRow {
  label: string;
  value: ReactNode;
}

/** Fields without a value are dropped rather than shown as dashes. */
export const fieldsToRows = (fields: DetailField[]): DetailRow[] =>
  fields
    .filter((field) => hasDetailValue(field.value))
    .map((field) => ({
      label: field.label,
      value:
        field.kind === 'timestamp' && typeof field.value === 'string' ? (
          <RelativeTime datetime={field.value} />
        ) : field.truncate ? (
          <span className="block truncate" title={formatMaybe(field.value)}>
            {formatMaybe(field.value)}
          </span>
        ) : (
          <span className="[overflow-wrap:anywhere]">{formatMaybe(field.value)}</span>
        ),
    }));
