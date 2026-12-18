// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Link } from '@nemo/common/src/components/PrefetchLink';
import { Breadcrumbs as KuiBreadcrumbs } from '@nvidia/foundations-react-core';
import { WORKSPACE_BREADCRUMB_ITEM } from '@studio/components/Breadcrumbs/constants';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { type FC, useMemo } from 'react';
import { useParams } from 'react-router';

// Breadcrumb links navigate "up" the hierarchy, so query/hash from the current detail context is irrelevant at the parent level and only leaks state.
const pathnameOnly = (href: string) => href.split(/[?#]/)[0];

export const Breadcrumbs: FC = () => {
  const { breadcrumbs } = useBreadcrumbs();
  const { workspace } = useParams();

  const items = useMemo(() => {
    const allItems = [];
    if (workspace) {
      allItems.push(WORKSPACE_BREADCRUMB_ITEM);
    }
    return allItems.concat(
      breadcrumbs.map(({ href, slotLabel, preserveQuery }, index) => {
        // The last item is the current page (KUI marks it aria-current="page"), so it is a label even when it has an href.
        const isCurrentPage = index === breadcrumbs.length - 1;
        if (isCurrentPage || !href) {
          return { children: slotLabel };
        }
        return {
          children: <Link to={preserveQuery ? href : pathnameOnly(href)}>{slotLabel}</Link>,
        };
      })
    );
  }, [breadcrumbs, workspace]);

  return <KuiBreadcrumbs items={items} />;
};
