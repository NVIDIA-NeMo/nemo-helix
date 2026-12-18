// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Link } from '@nemo/common/src/components/PrefetchLink';
import { FilesetPurpose } from '@nemo/sdk/generated/platform/schema/FilesetPurpose';
import { PANEL_COPY, type PanelPurpose } from '@studio/components/CreateFilesetPanel/constants';

interface CreatedFilesetToastProps {
  workspace: string;
  name: string;
  purpose?: PanelPurpose;
}

/**
 * Toast body for a fileset that finished creating after its panel closed, so `onCreated` no longer
 * applies. A router `Link`: Studio mounts its ToastProvider inside the root layout route, which
 * keeps the toast within the router context and lets the link navigate without a page reload.
 */
export function CreatedFilesetToast({
  workspace,
  name,
  purpose = FilesetPurpose.dataset,
}: CreatedFilesetToastProps) {
  const { noun, getDetailRoute } = PANEL_COPY[purpose];
  return (
    <span>
      {noun} <strong>{name}</strong> was created.{' '}
      <Link className="underline" to={getDetailRoute(workspace, name)}>
        View {noun.toLowerCase()}
      </Link>
    </span>
  );
}
