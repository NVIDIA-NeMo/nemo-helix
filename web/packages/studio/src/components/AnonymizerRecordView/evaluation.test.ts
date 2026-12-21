// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  readRecordEvaluation,
  verdictFor,
} from '@studio/components/AnonymizerRecordView/evaluation';
import {
  rewriteEvaluationRow,
  substituteEvaluationRow,
  traceRow,
  unscoredEvaluationRow,
} from '@studio/components/AnonymizerRecordView/testFixtures';

describe('verdictFor', () => {
  it.each([
    [null, 3, 3, 'unavailable'],
    [true, 0, 0, 'satisfied'],
    [true, 3, 3, 'satisfied'],
    [false, 3, 3, 'notSatisfied'],
    [false, 0, 3, 'notSatisfied'],
    [false, 2, 3, 'partial'],
  ] as const)('valid=%s with %i/%i is %s', (valid, agreed, total, verdict) => {
    expect(verdictFor(valid, agreed, total)).toBe(verdict);
  });
});

describe('readRecordEvaluation', () => {
  it('returns undefined for a run row with no evaluation columns', () => {
    expect(readRecordEvaluation(traceRow, false)).toBeUndefined();
  });

  it('reads every Substitute check with judge agreement counts', () => {
    const evaluation = readRecordEvaluation(substituteEvaluationRow, false);

    expect(evaluation?.coverage).toEqual({
      verdict: 'notSatisfied',
      score: 0.5,
      candidates: 2,
      missed: [{ value: 'veterinarian', label: 'occupation', reasoning: 'Job title.' }],
    });
    expect(evaluation?.detection).toMatchObject({ verdict: 'partial', agreed: 1, total: 2 });
    expect(evaluation?.typeFidelity).toMatchObject({ verdict: 'satisfied', agreed: 2, total: 2 });
    expect(evaluation?.attributeFidelity).toMatchObject({
      verdict: 'satisfied',
      agreed: 1,
      total: 1,
      items: [expect.objectContaining({ attributes: ['age_bucket'], passes: true })],
    });
    expect(evaluation?.relationalConsistency).toMatchObject({
      verdict: 'notSatisfied',
      agreed: 0,
      total: 1,
    });
    expect(evaluation?.judgeScores).toBeUndefined();
  });

  it('falls back to the invalid column when the raw judge output is missing', () => {
    const evaluation = readRecordEvaluation(
      {
        ...substituteEvaluationRow,
        _relational_consistency_judge: null,
        relational_consistency_invalid_relations: [
          { description: 'a <-> b', entities: ['a', 'b'], reasoning: 'Mismatch.' },
        ],
      },
      false
    );

    expect(evaluation?.relationalConsistency).toMatchObject({
      agreed: 0,
      total: 1,
      items: [expect.objectContaining({ description: 'a <-> b', passes: false })],
    });
  });

  it('reads JSON-encoded cells the same as decoded ones', () => {
    const evaluation = readRecordEvaluation(
      {
        ...substituteEvaluationRow,
        missed_entities: JSON.stringify(substituteEvaluationRow.missed_entities),
        _attribute_fidelity_judge: JSON.stringify(
          substituteEvaluationRow._attribute_fidelity_judge
        ),
      },
      false
    );

    expect(evaluation?.coverage?.missed).toHaveLength(1);
    expect(evaluation?.attributeFidelity?.total).toBe(1);
  });

  it('reads an INT64 candidate count serialized as a string or BigInt', () => {
    for (const candidates of ['2', BigInt(2)]) {
      const evaluation = readRecordEvaluation(
        { ...rewriteEvaluationRow, _entity_coverage_n_candidates: candidates },
        true
      );

      expect(evaluation?.coverage?.candidates).toBe(2);
    }
  });

  it('marks checks the judges could not score as unavailable', () => {
    const evaluation = readRecordEvaluation(unscoredEvaluationRow, false);

    expect(evaluation?.coverage?.verdict).toBe('unavailable');
    expect(evaluation?.typeFidelity?.verdict).toBe('unavailable');
  });

  it('treats Rewrite detection validity as a fraction', () => {
    const evaluation = readRecordEvaluation(
      { ...substituteEvaluationRow, detection_valid: 1, detection_invalid_entities: [] },
      true
    );

    expect(evaluation?.detection).toMatchObject({
      verdict: 'satisfied',
      agreed: 2,
      total: 2,
      score: 1,
    });
  });

  it('keeps an empty judge result when the judge wrote no scores', () => {
    const evaluation = readRecordEvaluation(
      { ...rewriteEvaluationRow, judge_evaluation: null },
      true
    );

    expect(evaluation?.judgeScores).toEqual([]);
  });

  it('reads Rewrite judge scores in their written order', () => {
    const evaluation = readRecordEvaluation(rewriteEvaluationRow, true);

    expect(evaluation?.judgeScores).toEqual([
      { criterion: 'privacy', score: 'high', reasoning: 'No identifiers remain.' },
      { criterion: 'quality', score: 'medium', reasoning: 'Lost the name.' },
      { criterion: 'style', score: 'low', reasoning: 'Stiff.' },
    ]);
    expect(evaluation?.isRewrite).toBe(true);
    expect(evaluation?.coverage).toMatchObject({ score: 0.5, candidates: 2 });
    expect(evaluation?.detection).toMatchObject({ score: 0.5, agreed: 1, total: 2 });
  });
});
