// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { formatDurationMs } from '@nemo/common/src/utils/date';
import type { Span, SpanEvaluationContext, Trace } from '@nemo/sdk/generated/platform/schema';

export const EMPTY_VALUE = '—';

/**
 * Re-exported so existing Intake call sites keep importing from this module; the
 * canonical implementation lives in `@nemo/common/src/utils/date`.
 */
export { formatDurationMs };

export type SpanHierarchyStatus = 'parent_outside_page' | 'cycle_or_unreachable';

export type SpanTableRow = Span & {
  hierarchyDepth: number;
  hierarchyStatus?: SpanHierarchyStatus;
};

/** A span and its descendants, for rendering the trace trajectory as a tree. */
export interface SpanTreeNode {
  span: Span;
  /** 0 for top-level spans, incrementing for each level of nesting. */
  depth: number;
  hierarchyStatus?: SpanHierarchyStatus;
  children: SpanTreeNode[];
}

/** A session trace and the summary spans used to render its trajectory. */
export interface SessionTrajectory {
  readonly trace: Trace;
  readonly spans: Span[];
  readonly spanTree: SpanTreeNode[];
}

export const formatInteger = (value: number | null | undefined): string => {
  if (value === null || value === undefined) {
    return EMPTY_VALUE;
  }
  return value.toLocaleString();
};

export const formatCost = (value: number | null | undefined): string => {
  if (value === null || value === undefined) {
    return EMPTY_VALUE;
  }
  if (value === 0) {
    return '$0.00';
  }
  if (Math.abs(value) < 0.01) {
    return `$${value.toFixed(6).replace(/0+$/, '').replace(/\.$/, '')}`;
  }
  return `$${value.toFixed(2)}`;
};

export const getSpanDurationMs = (span: Span): number | undefined => {
  if (!span.ended_at) {
    return undefined;
  }
  const startedAt = Date.parse(span.started_at);
  const endedAt = Date.parse(span.ended_at);
  if (Number.isNaN(startedAt) || Number.isNaN(endedAt)) {
    return undefined;
  }
  return Math.max(endedAt - startedAt, 0);
};

export const getTraceDisplayName = (trace: Trace): string => {
  return trace.name || trace.id;
};

export const getSpanDisplayName = (span: Span): string => {
  return span.name || span.tool_name || span.model || span.agent_name || span.kind;
};

export const getSpanSubject = (span: Span): string => {
  return (
    span.tool_name || span.model || span.agent_name || span.provider || span.project || span.kind
  );
};

export const formatMaybe = (value: string | number | boolean | null | undefined): string => {
  if (value === null || value === undefined || value === '') {
    return EMPTY_VALUE;
  }
  if (typeof value === 'number') {
    return formatInteger(value);
  }
  if (typeof value === 'boolean') {
    return value ? 'Yes' : 'No';
  }
  return value;
};

export const getEvaluationContextSummary = (
  context: SpanEvaluationContext | null | undefined
): string => {
  if (!context) {
    return EMPTY_VALUE;
  }
  return (
    context.evaluation_name ||
    context.test_case_name ||
    context.evaluation_id ||
    context.test_case_id ||
    EMPTY_VALUE
  );
};

export const hasEvaluationContext = (context: SpanEvaluationContext | null | undefined): boolean =>
  Boolean(
    context &&
    (context.evaluation_name ||
      context.test_case_name ||
      context.evaluation_id ||
      context.test_case_id)
  );

export const compareSpansByStartedAt = (a: Span, b: Span): number => {
  const aStartedAt = Date.parse(a.started_at);
  const bStartedAt = Date.parse(b.started_at);
  if (!Number.isNaN(aStartedAt) && !Number.isNaN(bStartedAt) && aStartedAt !== bStartedAt) {
    return aStartedAt - bStartedAt;
  }
  // Array.sort is stable, so tied timestamps retain the API's step-aware order.
  return 0;
};

export const buildSpanHierarchyRows = (spans: Span[]): SpanTableRow[] => {
  const spansById = new Map(spans.map((span) => [span.span_id, span]));
  const childrenByParent = new Map<string, Span[]>();
  const roots: Span[] = [];
  const orphans: Span[] = [];

  for (const span of spans) {
    if (span.parent_span_id && spansById.has(span.parent_span_id)) {
      const children = childrenByParent.get(span.parent_span_id) ?? [];
      children.push(span);
      childrenByParent.set(span.parent_span_id, children);
    } else if (span.parent_span_id) {
      orphans.push(span);
    } else {
      roots.push(span);
    }
  }

  for (const children of childrenByParent.values()) {
    children.sort(compareSpansByStartedAt);
  }
  roots.sort(compareSpansByStartedAt);
  orphans.sort(compareSpansByStartedAt);

  const rows: SpanTableRow[] = [];
  const visited = new Set<string>();

  const collect = (
    span: Span,
    depth: number,
    hierarchyStatus?: SpanTableRow['hierarchyStatus']
  ): void => {
    if (visited.has(span.span_id)) {
      return;
    }
    visited.add(span.span_id);
    rows.push({ ...span, hierarchyDepth: depth, hierarchyStatus });
    for (const child of childrenByParent.get(span.span_id) ?? []) {
      collect(child, depth + 1);
    }
  };

  for (const root of roots) {
    collect(root, 0);
  }

  for (const orphan of orphans) {
    collect(orphan, 0, 'parent_outside_page');
  }

  for (const span of spans) {
    collect(span, 0, 'cycle_or_unreachable');
  }

  return rows;
};

/**
 * Nested counterpart to {@link buildSpanHierarchyRows}: returns the spans as a
 * tree keyed by `parent_span_id`, applying the same ordering and the same
 * `parent_outside_page` / `cycle_or_unreachable` fallbacks for spans whose
 * parent is missing from the page or that form a cycle.
 */
export const buildSpanTree = (spans: Span[]): SpanTreeNode[] => {
  const spansById = new Map(spans.map((span) => [span.span_id, span]));
  const childrenByParent = new Map<string, Span[]>();
  const roots: Span[] = [];
  const orphans: Span[] = [];

  for (const span of spans) {
    if (span.parent_span_id && spansById.has(span.parent_span_id)) {
      const children = childrenByParent.get(span.parent_span_id) ?? [];
      children.push(span);
      childrenByParent.set(span.parent_span_id, children);
    } else if (span.parent_span_id) {
      orphans.push(span);
    } else {
      roots.push(span);
    }
  }

  for (const children of childrenByParent.values()) {
    children.sort(compareSpansByStartedAt);
  }
  roots.sort(compareSpansByStartedAt);
  orphans.sort(compareSpansByStartedAt);

  const visited = new Set<string>();

  const build = (
    span: Span,
    depth: number,
    hierarchyStatus?: SpanHierarchyStatus
  ): SpanTreeNode | undefined => {
    if (visited.has(span.span_id)) {
      return undefined;
    }
    visited.add(span.span_id);
    const children = (childrenByParent.get(span.span_id) ?? [])
      .map((child) => build(child, depth + 1))
      .filter((node): node is SpanTreeNode => node !== undefined);
    return { span, depth, hierarchyStatus, children };
  };

  const nodes: SpanTreeNode[] = [];
  const push = (node: SpanTreeNode | undefined): void => {
    if (node) {
      nodes.push(node);
    }
  };

  for (const root of roots) {
    push(build(root, 0));
  }
  for (const orphan of orphans) {
    push(build(orphan, 0, 'parent_outside_page'));
  }
  for (const span of spans) {
    push(build(span, 0, 'cycle_or_unreachable'));
  }

  return nodes;
};

/**
 * Overall wall-clock span of a set of spans: latest `ended_at` minus earliest
 * `started_at`. Used to summarize a trace/session from its spans. Returns
 * `undefined` when no usable timestamps are present.
 */
export const getSpansDurationMs = (spans: Span[]): number | undefined => {
  let earliestStart = Number.POSITIVE_INFINITY;
  let latestEnd = Number.NEGATIVE_INFINITY;

  for (const span of spans) {
    const startedAt = Date.parse(span.started_at);
    if (!Number.isNaN(startedAt)) {
      earliestStart = Math.min(earliestStart, startedAt);
    }
    const endedAt = span.ended_at ? Date.parse(span.ended_at) : Number.NaN;
    if (!Number.isNaN(endedAt)) {
      latestEnd = Math.max(latestEnd, endedAt);
    }
  }

  if (earliestStart === Number.POSITIVE_INFINITY || latestEnd === Number.NEGATIVE_INFINITY) {
    return undefined;
  }
  return Math.max(latestEnd - earliestStart, 0);
};
