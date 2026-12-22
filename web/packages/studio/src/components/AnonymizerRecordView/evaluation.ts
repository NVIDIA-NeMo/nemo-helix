// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  decodeCell,
  parseReplacements,
  REPLACEMENT_MAP_COLUMN,
  wrappedList,
} from '@studio/components/AnonymizerRecordView/parse';
import { asRecord } from '@studio/util/guards';

export const EVALUATION_COLUMNS = {
  entityCoverage: 'entity_coverage',
  missedEntities: 'missed_entities',
  coverageCandidates: '_entity_coverage_n_candidates',
  detectionValid: 'detection_valid',
  detectionInvalidEntities: 'detection_invalid_entities',
  entitiesByValue: '_entities_by_value',
  typeFidelityValid: 'type_fidelity_valid',
  typeFidelityInvalidReplacements: 'type_fidelity_invalid_replacements',
  attributeFidelityValid: 'attribute_fidelity_valid',
  attributeFidelityInvalidEntities: 'attribute_fidelity_invalid_entities',
  attributeFidelityJudge: '_attribute_fidelity_judge',
  relationalConsistencyValid: 'relational_consistency_valid',
  relationalConsistencyInvalidRelations: 'relational_consistency_invalid_relations',
  relationalConsistencyJudge: '_relational_consistency_judge',
  judgeEvaluation: 'judge_evaluation',
} as const;

export type Verdict = 'satisfied' | 'partial' | 'notSatisfied' | 'unavailable';

export const VERDICT_LABELS: Record<Verdict, string> = {
  satisfied: 'Satisfied',
  partial: 'Partially Satisfied',
  notSatisfied: 'Not Satisfied',
  unavailable: 'Unavailable',
};

export interface EntityFinding {
  readonly value: string;
  readonly label: string;
  readonly reasoning: string;
}

export interface ReplacementFinding {
  readonly original: string;
  readonly label: string;
  readonly synthetic: string;
  readonly reasoning: string;
}

export interface AttributeCheck extends ReplacementFinding {
  readonly attributes: readonly string[];
  readonly passes: boolean;
}

export interface RelationCheck {
  readonly description: string;
  readonly entities: readonly string[];
  readonly passes: boolean;
  readonly reasoning: string;
}

export interface JudgeScore {
  readonly criterion: string;
  readonly score: string;
  readonly reasoning: string;
}

/** `agreed` of `total` items the judge accepted; `total` is 0 when the judge saw nothing to check. */
export interface AgreementCheck<T> {
  readonly verdict: Verdict;
  readonly agreed: number;
  readonly total: number;
  readonly items: readonly T[];
}

export interface CoverageCheck {
  readonly verdict: Verdict;
  readonly score: number | null;
  readonly candidates: number | null;
  readonly missed: readonly EntityFinding[];
}

/** Rewrite scores detection as the fraction of detections the judge accepted. */
export interface DetectionCheck extends AgreementCheck<EntityFinding> {
  readonly score: number | null;
}

export interface RecordEvaluation {
  readonly isRewrite: boolean;
  readonly coverage?: CoverageCheck;
  readonly detection?: DetectionCheck;
  readonly typeFidelity?: AgreementCheck<ReplacementFinding>;
  readonly attributeFidelity?: AgreementCheck<AttributeCheck>;
  readonly relationalConsistency?: AgreementCheck<RelationCheck>;
  /** Empty when the judge ran but wrote no scores, as the library does when the judge fails. */
  readonly judgeScores?: readonly JudgeScore[];
}

const asText = (value: unknown): string => (typeof value === 'string' ? value : '');

/** INT64 columns reach us as BigInt, or as a string once the preview serializes rows to JSONL. */
const asNumber = (value: unknown): number | null => {
  let number: number | null = null;
  if (typeof value === 'number') {
    number = value;
  } else if (typeof value === 'bigint') {
    number = Number(value);
  } else if (typeof value === 'string' && value.trim() !== '') {
    number = Number(value);
  }
  return number !== null && Number.isFinite(number) ? number : null;
};

const asTextList = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((entry): entry is string => typeof entry === 'string') : [];

/** Replace writes a boolean; Rewrite writes the fraction of detections the judge accepted. */
const asValidity = (value: unknown): boolean | null => {
  if (typeof value === 'boolean') {
    return value;
  }
  const fraction = asNumber(value);
  if (fraction === null) {
    return null;
  }
  return fraction >= 1;
};

/** Mirrors the library's report: an explicit failing verdict wins over a clean count. */
export const verdictFor = (valid: boolean | null, agreed: number, total: number): Verdict => {
  if (valid === null) {
    return 'unavailable';
  }
  if (total === 0 && valid) {
    return 'satisfied';
  }
  if (!valid && agreed >= total) {
    return 'notSatisfied';
  }
  if (agreed >= total) {
    return 'satisfied';
  }
  if (agreed === 0) {
    return 'notSatisfied';
  }
  return 'partial';
};

const listOf = <T>(cell: unknown, read: (row: Record<string, unknown>) => T): T[] => {
  const decoded = decodeCell(cell);
  if (!Array.isArray(decoded)) {
    return [];
  }
  return decoded.flatMap((entry) => {
    const row = asRecord(entry);
    return row ? [read(row)] : [];
  });
};

const toEntityFinding = (row: Record<string, unknown>): EntityFinding => ({
  value: asText(row.value),
  label: asText(row.label),
  reasoning: asText(row.reasoning),
});

const toReplacementFinding = (row: Record<string, unknown>): ReplacementFinding => ({
  original: asText(row.original),
  label: asText(row.label),
  synthetic: asText(row.synthetic),
  reasoning: asText(row.reasoning),
});

const toAttributeCheck = (row: Record<string, unknown>): AttributeCheck => ({
  ...toReplacementFinding(row),
  attributes: asTextList(row.attributes_checked),
  passes: row.passes === true,
});

const toRelationCheck = (row: Record<string, unknown>): RelationCheck => ({
  description: asText(row.description),
  entities: asTextList(row.entities),
  passes: row.passes === true,
  reasoning: asText(row.reasoning),
});

const countDetectedPairs = (cell: unknown): number =>
  wrappedList(cell, 'entities_by_value').reduce<number>(
    (count, entry) => count + asTextList(asRecord(entry)?.labels).length,
    0
  );

const readCoverage = (row: Record<string, unknown>): CoverageCheck => {
  const score = asNumber(row[EVALUATION_COLUMNS.entityCoverage]);
  const candidates = asNumber(row[EVALUATION_COLUMNS.coverageCandidates]);
  const missed = listOf(row[EVALUATION_COLUMNS.missedEntities], toEntityFinding);
  let verdict: Verdict = 'notSatisfied';
  if (score === null) {
    verdict = 'unavailable';
  } else if (candidates === 0 || score >= 1) {
    verdict = 'satisfied';
  }
  return { verdict, score, candidates, missed };
};

const readDetection = (row: Record<string, unknown>): DetectionCheck => {
  const items = listOf(row[EVALUATION_COLUMNS.detectionInvalidEntities], toEntityFinding);
  const total = countDetectedPairs(row[EVALUATION_COLUMNS.entitiesByValue]);
  const agreed = Math.max(total - items.length, 0);
  const valid = asValidity(row[EVALUATION_COLUMNS.detectionValid]);
  const score = asNumber(row[EVALUATION_COLUMNS.detectionValid]);
  return { verdict: verdictFor(valid, agreed, total), agreed, total, items, score };
};

const readTypeFidelity = (row: Record<string, unknown>): AgreementCheck<ReplacementFinding> => {
  const items = listOf(
    row[EVALUATION_COLUMNS.typeFidelityInvalidReplacements],
    toReplacementFinding
  );
  const total = parseReplacements(row[REPLACEMENT_MAP_COLUMN]).length;
  const agreed = Math.max(total - items.length, 0);
  const valid = asValidity(row[EVALUATION_COLUMNS.typeFidelityValid]);
  return { verdict: verdictFor(valid, agreed, total), agreed, total, items };
};

/** The judge's full output lists passing checks too; the invalid column only has failures. */
const readPassFailChecks = <T extends { readonly passes: boolean }>(
  validCell: unknown,
  judgeCell: unknown,
  judgeKey: string,
  invalidCell: unknown,
  read: (row: Record<string, unknown>) => T
): AgreementCheck<T> => {
  const judged = listOf(asRecord(decodeCell(judgeCell))?.[judgeKey], read);
  const items = judged.length
    ? judged
    : listOf(invalidCell, (entry) => ({ ...read(entry), passes: false }));
  const agreed = items.filter((item) => item.passes).length;
  const valid = asValidity(validCell);
  return { verdict: verdictFor(valid, agreed, items.length), agreed, total: items.length, items };
};

const readJudgeScores = (cell: unknown): JudgeScore[] => {
  const judged = asRecord(decodeCell(cell));
  if (!judged) {
    return [];
  }
  return Object.entries(judged).flatMap(([criterion, result]) => {
    const scored = asRecord(result);
    const score = scored?.score;
    if (typeof score !== 'string' && typeof score !== 'number') {
      return [];
    }
    return [{ criterion, score: String(score), reasoning: asText(scored?.reasoning) }];
  });
};

/** Undefined when the row has no evaluation columns, as on a run's own results. */
export const readRecordEvaluation = (
  row: Record<string, unknown>,
  isRewrite: boolean
): RecordEvaluation | undefined => {
  const has = (column: string): boolean => column in row;
  const checks: Omit<RecordEvaluation, 'isRewrite'> = {
    coverage: has(EVALUATION_COLUMNS.entityCoverage) ? readCoverage(row) : undefined,
    detection: has(EVALUATION_COLUMNS.detectionValid) ? readDetection(row) : undefined,
    typeFidelity: has(EVALUATION_COLUMNS.typeFidelityValid) ? readTypeFidelity(row) : undefined,
    attributeFidelity: has(EVALUATION_COLUMNS.attributeFidelityValid)
      ? readPassFailChecks(
          row[EVALUATION_COLUMNS.attributeFidelityValid],
          row[EVALUATION_COLUMNS.attributeFidelityJudge],
          'entities',
          row[EVALUATION_COLUMNS.attributeFidelityInvalidEntities],
          toAttributeCheck
        )
      : undefined,
    relationalConsistency: has(EVALUATION_COLUMNS.relationalConsistencyValid)
      ? readPassFailChecks(
          row[EVALUATION_COLUMNS.relationalConsistencyValid],
          row[EVALUATION_COLUMNS.relationalConsistencyJudge],
          'relations',
          row[EVALUATION_COLUMNS.relationalConsistencyInvalidRelations],
          toRelationCheck
        )
      : undefined,
    judgeScores: has(EVALUATION_COLUMNS.judgeEvaluation)
      ? readJudgeScores(row[EVALUATION_COLUMNS.judgeEvaluation])
      : undefined,
  };
  if (Object.values(checks).every((check) => check === undefined)) {
    return undefined;
  }
  return { ...checks, isRewrite };
};
