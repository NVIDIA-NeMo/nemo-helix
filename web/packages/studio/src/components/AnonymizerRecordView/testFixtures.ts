// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  AnonymizerEntity,
  EntityReplacement,
} from '@studio/components/AnonymizerRecordView/types';

export const ORIGINAL = 'Bobby, a 40-year-old veterinarian.';
export const REPLACED = 'Teddy, a 45-year-old veterinarian.';

/** The parsed shape. Kept literal so `parseEntities` is asserted against data, not a second mapping. */
export const entities: AnonymizerEntity[] = [
  { value: 'Bobby', label: 'first_name', start: 0, end: 5 },
  { value: '40', label: 'age', start: 9, end: 11 },
];

export const replacements: EntityReplacement[] = [
  { original: 'Bobby', label: 'first_name', synthetic: 'Teddy' },
  { original: '40', label: 'age', synthetic: '45' },
];

export const traceRow = {
  biography: ORIGINAL,
  biography_replaced: REPLACED,
  final_entities: {
    entities: [
      { value: 'Bobby', label: 'first_name', start_position: 0, end_position: 5 },
      { value: '40', label: 'age', start_position: 9, end_position: 11 },
    ],
  },
  _replacement_map: { replacements },
};

export const substituteEvaluationRow = {
  ...traceRow,
  _entities_by_value: {
    entities_by_value: [
      { value: 'Bobby', labels: ['first_name'] },
      { value: '40', labels: ['age'] },
    ],
  },
  entity_coverage: 0.5,
  _entity_coverage_n_candidates: 2,
  missed_entities: [{ value: 'veterinarian', label: 'occupation', reasoning: 'Job title.' }],
  detection_valid: false,
  detection_invalid_entities: [{ value: '40', label: 'age', reasoning: 'Not an age here.' }],
  type_fidelity_valid: true,
  type_fidelity_invalid_replacements: [],
  attribute_fidelity_valid: true,
  attribute_fidelity_invalid_entities: [],
  _attribute_fidelity_judge: {
    all_valid: true,
    entities: [
      {
        original: '40',
        label: 'age',
        synthetic: '45',
        attributes_checked: ['age_bucket'],
        passes: true,
        reasoning: 'Same bucket.',
      },
    ],
  },
  relational_consistency_valid: false,
  relational_consistency_invalid_relations: [],
  _relational_consistency_judge: {
    all_consistent: false,
    relations: [
      {
        description: 'first_name <-> age',
        entities: ['Bobby -> Teddy', '40 -> 45'],
        passes: false,
        reasoning: 'Ages drift.',
      },
    ],
  },
};

export const unscoredEvaluationRow = {
  ...traceRow,
  entity_coverage: null,
  _entity_coverage_n_candidates: null,
  missed_entities: [],
  type_fidelity_valid: null,
  type_fidelity_invalid_replacements: [],
};

export const rewriteEvaluationRow = {
  biography: ORIGINAL,
  biography_rewritten: 'A veterinarian in their forties.',
  judge_evaluation: {
    privacy: { score: 'high', reasoning: 'No identifiers remain.' },
    quality: { score: 'medium', reasoning: 'Lost the name.' },
    style: { score: 'low', reasoning: 'Stiff.' },
  },
  entity_coverage: 0.5,
  _entity_coverage_n_candidates: 2,
  missed_entities: [{ value: 'veterinarian', label: 'occupation', reasoning: 'Job title.' }],
  _entities_by_value: {
    entities_by_value: [
      { value: 'Bobby', labels: ['first_name'] },
      { value: '40', labels: ['age'] },
    ],
  },
  detection_valid: 0.5,
  detection_invalid_entities: [{ value: '40', label: 'age', reasoning: 'Not an age here.' }],
  _sensitivity_disposition: {
    sensitivity_disposition: [
      {
        entity_value: 'Bobby',
        entity_label: 'first_name',
        sensitivity: 'high',
        protection_method_suggestion: 'replace',
        protection_reason: 'Names the person.',
      },
      {
        entity_value: '40',
        entity_label: 'age',
        sensitivity: 'medium',
        protection_method_suggestion: 'leave_as_is',
        low_sensitivity_reason: 'Common age.',
      },
    ],
  },
};
