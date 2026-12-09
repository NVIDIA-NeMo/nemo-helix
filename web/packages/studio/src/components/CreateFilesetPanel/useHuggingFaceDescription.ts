// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { HuggingFaceFields } from '@studio/components/CreateFilesetPanel/parseSource';
import { useQuery } from '@tanstack/react-query';

/** The fileset description limit the old create modal also trimmed to. */
const INFERRED_DESCRIPTION_MAX_LENGTH = 255;

interface HuggingFaceRepoResponse {
  cardData?: { description?: string } | null;
}

async function fetchCardDescription(
  repo: HuggingFaceFields,
  signal: AbortSignal
): Promise<string | null> {
  const resource = repo.repo_type === 'dataset' ? 'datasets' : 'models';
  const response = await fetch(`https://huggingface.co/api/${resource}/${repo.repo_id}`, {
    signal,
    headers: { Accept: 'application/json' },
  });
  if (!response.ok) {
    return null;
  }
  const body = (await response.json()) as HuggingFaceRepoResponse;
  // Only the card's front-matter description is short enough to use; a README excerpt would be cut mid-sentence.
  const description = body.cardData?.description?.trim();
  return description ? description.slice(0, INFERRED_DESCRIPTION_MAX_LENGTH) : null;
}

/**
 * The card description of a public HuggingFace model or dataset, fetched from the browser. Private
 * and gated repos, spaces, and blocked or failed requests resolve to `null`: the user's HF token is
 * a server-side secret, so this can only fill in what is public.
 */
export function useHuggingFaceDescription(repo: HuggingFaceFields | undefined) {
  const queryRepo = repo && repo.repo_type !== 'space' ? repo : undefined;
  return useQuery({
    queryKey: ['huggingFaceCardDescription', queryRepo?.repo_type, queryRepo?.repo_id],
    queryFn: async ({ signal }) => {
      if (!queryRepo) {
        return null;
      }
      try {
        return await fetchCardDescription(queryRepo, signal);
      } catch {
        return null;
      }
    },
    enabled: Boolean(queryRepo),
    staleTime: 5 * 60 * 1000,
    retry: false,
  });
}
