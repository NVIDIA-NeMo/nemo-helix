/*
 * SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 */

const KUBERNETES_SERVICE_DNS_SUFFIX = 'svc.cluster.local';

export const isUnroutableHost = (url: string): boolean => {
  try {
    const host = new URL(url).hostname
      .replace(/^\[|\]$/g, '')
      .replace(/\.$/, '')
      .toLowerCase();
    const isWildcardHost = host === '0.0.0.0' || host === '::' || host === '0:0:0:0:0:0:0:0';
    // Browsers outside Kubernetes cannot resolve Service DNS names. Match the
    // configured Service DNS suffix exactly so public hosts like
    // api.svc.example.com remain valid explicit overrides. Dotless
    // non-localhost names are treated as likely short Service names.
    const isDotlessNonLocalhost =
      host !== 'localhost' && !host.includes('.') && !host.includes(':');
    const isKubernetesServiceDnsName =
      host === KUBERNETES_SERVICE_DNS_SUFFIX || host.endsWith(`.${KUBERNETES_SERVICE_DNS_SUFFIX}`);
    return isWildcardHost || isKubernetesServiceDnsName || isDotlessNonLocalhost;
  } catch {
    return false;
  }
};

export const resolveBrowserBaseUrl = (envValue: string | undefined): string => {
  if (envValue && !isUnroutableHost(envValue)) {
    return envValue;
  }
  return typeof window !== 'undefined' ? window.location.origin : '';
};

/**
 * Drops trailing slashes. A loop rather than `/\/+$/`, which backtracks quadratically on long runs
 * of `/` that are not at the end of the string.
 */
export const trimTrailingSlashes = (value: string): string => {
  let end = value.length;
  while (end > 0 && value[end - 1] === '/') {
    end -= 1;
  }
  return value.slice(0, end);
};

/** Drops leading and trailing slashes, in linear time (see {@link trimTrailingSlashes}). */
export const trimSlashes = (value: string): string => {
  let start = 0;
  while (start < value.length && value[start] === '/') {
    start += 1;
  }
  return trimTrailingSlashes(value.slice(start));
};
