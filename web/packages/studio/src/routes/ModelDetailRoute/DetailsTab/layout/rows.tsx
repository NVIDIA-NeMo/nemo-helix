// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import type { KeyValueGroupItemData } from '@nvidia/foundations-react-core';
import {
  type DetailField,
  hasDetailValue,
} from '@studio/routes/ModelDetailRoute/DetailsTab/fields';
import { formatMaybe } from '@studio/util/intakeTelemetry';
import type { ReactNode } from 'react';

const renderFieldValue = (field: DetailField): ReactNode => {
  if (field.kind === 'timestamp' && typeof field.value === 'string') {
    return <RelativeTime datetime={field.value} />;
  }
  const text = formatMaybe(field.value);
  return field.truncate ? (
    <span className="block truncate" title={text}>
      {text}
    </span>
  ) : (
    text
  );
};

/** Fields without a value are dropped rather than shown as dashes. */
export const fieldsToRows = (fields: DetailField[]): KeyValueGroupItemData[] =>
  fields
    .filter((field) => hasDetailValue(field.value))
    .map((field) => ({ slotLabel: field.label, slotValue: renderFieldValue(field) }));
