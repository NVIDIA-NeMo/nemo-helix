// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useState } from 'react';

/**
 * A number that goes up each time `uploading` ends.
 *
 * An upload can change content without changing path or size, so the end of every upload counts as
 * a change. Bumped while rendering so it lands in the same render as the new listing and anything
 * keyed on it reacts once.
 */
export const useUploadRevision = (uploading: boolean): number => {
  const [uploadRevision, setUploadRevision] = useState(0);
  const [wasUploading, setWasUploading] = useState(uploading);
  if (wasUploading !== uploading) {
    setWasUploading(uploading);
    if (!uploading) {
      setUploadRevision((revision) => revision + 1);
    }
  }
  return uploadRevision;
};
