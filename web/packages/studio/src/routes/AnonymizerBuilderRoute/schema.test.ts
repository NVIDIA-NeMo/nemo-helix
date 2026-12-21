// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  BUILTIN_DETECTOR_VALUE,
  DETECTION_ROLES,
  DETECTOR_ROLE,
  MAX_PREVIEW_ROWS,
  REPLACE_ROLE,
  REWRITE_ROLES,
  ROLE_LABELS,
} from '@studio/routes/AnonymizerBuilderRoute/constants';
import {
  anonymizerFormSchema,
  buildAnonymizerJobRequest,
  buildAnonymizerPreviewRequest,
  getAnonymizerFormDefaults,
  type AnonymizerFormData,
} from '@studio/routes/AnonymizerBuilderRoute/schema';

const ALL_ROLES = [...DETECTION_ROLES, REPLACE_ROLE, ...REWRITE_ROLES];
const DEFAULT_LABELS = ['email', 'ssn', 'first_name'];

const roleModels = (model: string, provider: string): AnonymizerFormData['roleModels'] =>
  Object.fromEntries(ALL_ROLES.map((role) => [role, { modelId: role, model, provider }]));

const form = (overrides: Partial<AnonymizerFormData> = {}): AnonymizerFormData => ({
  ...getAnonymizerFormDefaults(),
  source: 'https://example.com/data.csv',
  roleModels: roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia'),
  ...overrides,
});

describe('buildAnonymizerJobRequest', () => {
  it('tags each replace strategy with its kind', () => {
    for (const strategy of ['substitute', 'redact', 'annotate', 'hash'] as const) {
      const req = buildAnonymizerJobRequest(form({ strategy }));
      expect((req.spec.config.replace as { kind: string }).kind).toBe(strategy);
    }
  });

  it('substitute sends only the kind', () => {
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute' }));
    expect(req.spec.config).toEqual({ replace: { kind: 'substitute' } });
  });

  it('carries strategy params for redact and hash, omitting empty templates', () => {
    const redact = buildAnonymizerJobRequest(
      form({ strategy: 'redact', redactTemplate: '  <{label}>  ', redactNormalizeLabel: false })
    );
    expect(redact.spec.config.replace).toEqual({
      kind: 'redact',
      normalize_label: false,
      format_template: '<{label}>',
    });

    const hash = buildAnonymizerJobRequest(
      form({ strategy: 'hash', hashAlgorithm: 'sha1', hashDigestLength: 12, hashTemplate: '' })
    );
    expect(hash.spec.config.replace).toEqual({
      kind: 'hash',
      algorithm: 'sha1',
      digest_length: 12,
    });
  });

  it('routes rewrite to config.rewrite with the library defaults', () => {
    const req = buildAnonymizerJobRequest(form({ strategy: 'rewrite' }));
    expect(req.spec.config).toEqual({
      rewrite: {
        risk_tolerance: 'low',
        max_repair_iterations: 3,
        strict_entity_protection: false,
      },
    });
  });

  it('sends privacy_goal only in custom mode, trimming both fields', () => {
    const custom = buildAnonymizerJobRequest(
      form({
        strategy: 'rewrite',
        privacyGoalMode: 'custom',
        privacyProtect: '  patient identifiers  ',
        privacyPreserve: '  clinical findings  ',
      })
    );
    expect(custom.spec.config.rewrite?.privacy_goal).toEqual({
      protect: 'patient identifiers',
      preserve: 'clinical findings',
    });

    const defaults = buildAnonymizerJobRequest(
      form({ strategy: 'rewrite', privacyGoalMode: 'default', privacyProtect: 'ignored' })
    );
    expect(defaults.spec.config.rewrite?.privacy_goal).toBeUndefined();
  });

  it('omits blank rewrite instructions and carries the tuned params', () => {
    const blank = buildAnonymizerJobRequest(
      form({ strategy: 'rewrite', rewriteInstructions: '   ' })
    );
    expect(blank.spec.config.rewrite?.instructions).toBeUndefined();

    const tuned = buildAnonymizerJobRequest(
      form({
        strategy: 'rewrite',
        rewriteInstructions: '  keep the tone  ',
        riskTolerance: 'minimal',
        maxRepairRounds: 0,
        strictEntityProtection: true,
      })
    );
    expect(tuned.spec.config.rewrite).toEqual({
      instructions: 'keep the tone',
      risk_tolerance: 'minimal',
      max_repair_iterations: 0,
      strict_entity_protection: true,
    });
  });

  it('drops rewrite params when a replace strategy is selected', () => {
    const req = buildAnonymizerJobRequest(
      form({ strategy: 'redact', privacyGoalMode: 'custom', privacyProtect: 'names' })
    );
    expect(req.spec.config.rewrite).toBeUndefined();
  });

  it('trims the source and omits empty optional fields', () => {
    const req = buildAnonymizerJobRequest(
      form({ source: '  s3://x.csv  ', textColumn: '', dataSummary: '   ' })
    );
    expect(req.spec.data.source).toBe('s3://x.csv');
    expect(req.spec.data.text_column).toBeUndefined();
    expect(req.spec.data.data_summary).toBeUndefined();
  });

  it('deduplicates identical role models into a single model_config per param set', () => {
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute' }));
    expect(req.spec.model_configs).toEqual([
      {
        alias: 'model-1',
        model: 'nvidia/nemotron-3-nano-30b-a3b',
        provider: 'default/nvidia',
        inference_parameters: { timeout: 500 },
      },
      {
        alias: 'model-2',
        model: 'nvidia/nemotron-3-nano-30b-a3b',
        provider: 'default/nvidia',
        inference_parameters: { timeout: 500, max_tokens: 16384, temperature: 0.3, top_p: 0.95 },
      },
    ]);
  });

  it('sends no sampling params to the GLiNER detector, even when the form holds them', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[DETECTOR_ROLE] = {
      modelId: 'gliner',
      model: 'nvidia/gliner-pii',
      provider: 'default/nvidia',
      params: { temperature: 0.9, top_p: 0.5, max_tokens: 2048, max_parallel_requests: 1 },
    };
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute', roleModels: models }));
    const detectorAlias = req.spec.selected_models?.detection?.[DETECTOR_ROLE];
    const detector = req.spec.model_configs?.find((config) => config.alias === detectorAlias);
    expect(detector?.inference_parameters).toEqual({ timeout: 500, max_parallel_requests: 1 });
  });

  it('emits one model_config per unique model+provider', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[DETECTION_ROLES[0]] = {
      modelId: 'gliner',
      model: 'nvidia/gliner-pii',
      provider: 'default/nvidia',
    };
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute', roleModels: models }));
    expect(req.spec.model_configs).toHaveLength(2);
    expect(req.spec.selected_models?.detection?.[DETECTION_ROLES[0]]).not.toBe(
      req.spec.selected_models?.replace?.[REPLACE_ROLE]
    );
  });

  it('maps detection + replace roles for substitute, detection + rewrite for rewrite', () => {
    const sub = buildAnonymizerJobRequest(form({ strategy: 'substitute' })).spec.selected_models;
    expect(sub?.detection?.entity_detector).toBe('model-1');
    expect(sub?.replace?.replacement_generator).toBe('model-2');
    expect(sub?.rewrite).toBeUndefined();

    const rew = buildAnonymizerJobRequest(form({ strategy: 'rewrite' })).spec.selected_models;
    expect(rew?.detection?.entity_detector).toBe('model-1');
    expect(rew?.rewrite?.rewriter).toBe('model-2');
  });

  it('maps the replacement generator for rewrite so the backend alias check passes', () => {
    const rew = buildAnonymizerJobRequest(form({ strategy: 'rewrite' })).spec.selected_models;
    expect(rew?.replace?.[REPLACE_ROLE]).toBe('model-2');
  });

  it('omits entity_detector and emits no detector model_config when the built-in detector is used', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[DETECTOR_ROLE] = { modelId: BUILTIN_DETECTOR_VALUE, model: '', provider: '' };
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute', roleModels: models }));

    // The service runs its in-process GLiNER2 precisely when the request names no entity_detector.
    expect(req.spec.selected_models?.detection).not.toHaveProperty('entity_detector');
    expect(req.spec.selected_models?.detection?.entity_validator).toBeTruthy();
    expect(req.spec.model_configs?.some((config) => config.model === '')).toBe(false);
  });

  it('maps only detection roles for redact/annotate/hash', () => {
    for (const strategy of ['redact', 'annotate', 'hash'] as const) {
      const selected = buildAnonymizerJobRequest(form({ strategy })).spec.selected_models;
      expect(selected?.detection?.entity_detector).toBe('model-1');
      expect(selected?.replace).toBeUndefined();
      expect(selected?.rewrite).toBeUndefined();
    }
  });

  it('exposes a label for every configurable role', () => {
    for (const role of ALL_ROLES) {
      expect(ROLE_LABELS[role]).toBeTruthy();
    }
  });

  it('sends only the picked labels when defaults are excluded', () => {
    const custom = buildAnonymizerJobRequest(
      form({ entityMode: 'custom', includeDefaultEntities: false, entityLabels: ['email', 'ssn'] }),
      DEFAULT_LABELS
    );
    expect(custom.spec.config.detect).toEqual({ entity_labels: ['email', 'ssn'] });
  });

  it('merges defaults with custom picks when defaults are included', () => {
    const merged = buildAnonymizerJobRequest(
      form({
        entityMode: 'custom',
        includeDefaultEntities: true,
        entityLabels: ['email', 'ice_cream_flavor'],
      }),
      DEFAULT_LABELS
    );
    expect(merged.spec.config.detect).toEqual({
      entity_labels: [...DEFAULT_LABELS, 'ice_cream_flavor'],
    });
  });

  it('omits detect when the selection adds nothing to the defaults', () => {
    const defaultsOnly = buildAnonymizerJobRequest(
      form({ entityMode: 'custom', includeDefaultEntities: true, entityLabels: [] }),
      DEFAULT_LABELS
    );
    expect(defaultsOnly.spec.config.detect).toBeUndefined();

    const subsetOfDefaults = buildAnonymizerJobRequest(
      form({ entityMode: 'custom', includeDefaultEntities: true, entityLabels: ['email'] }),
      DEFAULT_LABELS
    );
    expect(subsetOfDefaults.spec.config.detect).toBeUndefined();
  });

  it('treats a duplicated default as no addition', () => {
    const req = buildAnonymizerJobRequest(
      form({ entityMode: 'custom', includeDefaultEntities: true, entityLabels: ['email'] }),
      [...DEFAULT_LABELS, 'email']
    );
    expect(req.spec.config.detect).toBeUndefined();
  });

  it('ignores entity labels in auto-detect mode', () => {
    const auto = buildAnonymizerJobRequest(
      form({ entityMode: 'auto', entityLabels: ['email'] }),
      DEFAULT_LABELS
    );
    expect(auto.spec.config.detect).toBeUndefined();
  });

  it('attaches inference_parameters and splits configs when params differ', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models['entity_validator'] = {
      modelId: 'nemotron',
      model: 'nvidia/nemotron-3-nano-30b-a3b',
      provider: 'default/nvidia',
      params: { temperature: 0.1 },
    };
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute', roleModels: models }));
    expect(req.spec.model_configs).toHaveLength(3);
    const validatorAlias = req.spec.selected_models?.detection?.['entity_validator'];
    const validator = req.spec.model_configs?.find((config) => config.alias === validatorAlias);
    expect(validator?.inference_parameters).toEqual({
      timeout: 500,
      max_tokens: 16384,
      temperature: 0.1,
      top_p: 0.95,
    });
  });

  it('sends a role reasoning setting in extra_body, the only place Data Designer forwards it', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[REPLACE_ROLE] = { ...models[REPLACE_ROLE], reasoning: { effort: 'low' } };
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute', roleModels: models }));
    const replaceAlias = req.spec.selected_models?.replace?.[REPLACE_ROLE];
    const validatorAlias = req.spec.selected_models?.detection?.['entity_validator'];
    const configFor = (alias: unknown) =>
      req.spec.model_configs?.find((config) => config.alias === alias);

    expect(configFor(replaceAlias)?.inference_parameters?.extra_body).toEqual({
      reasoning: { effort: 'low' },
    });
    expect(configFor(validatorAlias)?.inference_parameters).not.toHaveProperty('extra_body');
  });

  it('lowers the default max tokens to the model output limit', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[REPLACE_ROLE] = { ...models[REPLACE_ROLE], maxTokensLimit: 4096 };
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute', roleModels: models }));
    const replaceAlias = req.spec.selected_models?.replace?.[REPLACE_ROLE];
    const replace = req.spec.model_configs?.find((config) => config.alias === replaceAlias);
    expect(replace?.inference_parameters).toMatchObject({ max_tokens: 4096 });
  });

  it('caps a chosen max tokens at the model output limit', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[REPLACE_ROLE] = {
      ...models[REPLACE_ROLE],
      params: { max_tokens: 60000 },
      maxTokensLimit: 32000,
    };
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute', roleModels: models }));
    const replaceAlias = req.spec.selected_models?.replace?.[REPLACE_ROLE];
    const replace = req.spec.model_configs?.find((config) => config.alias === replaceAlias);
    expect(replace?.inference_parameters).toMatchObject({ max_tokens: 32000 });
  });

  it('lowers a reasoning budget to fit below max tokens', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[REPLACE_ROLE] = {
      ...models[REPLACE_ROLE],
      params: { max_tokens: 2048 },
      reasoning: { enabled: true, max_tokens: 8192 },
    };
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute', roleModels: models }));
    const replaceAlias = req.spec.selected_models?.replace?.[REPLACE_ROLE];
    const replace = req.spec.model_configs?.find((config) => config.alias === replaceAlias);
    expect(replace?.inference_parameters).toMatchObject({
      max_tokens: 2048,
      extra_body: { reasoning: { enabled: true, max_tokens: 2047 } },
    });
  });

  it("drops a reasoning budget that max tokens would push under the model's minimum", () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[REPLACE_ROLE] = {
      ...models[REPLACE_ROLE],
      params: { max_tokens: 512 },
      reasoning: { enabled: true, max_tokens: 2048 },
      reasoningBudgetMinimum: 1024,
    };
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute', roleModels: models }));
    const replaceAlias = req.spec.selected_models?.replace?.[REPLACE_ROLE];
    const replace = req.spec.model_configs?.find((config) => config.alias === replaceAlias);
    expect(replace?.inference_parameters).toMatchObject({
      max_tokens: 512,
      extra_body: { reasoning: { enabled: true } },
    });
  });

  it('drops a reasoning setting from the GLiNER detector', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[DETECTOR_ROLE] = {
      modelId: 'gliner',
      model: 'nvidia/gliner-pii',
      provider: 'default/nvidia',
      reasoning: { enabled: false },
    };
    const req = buildAnonymizerJobRequest(form({ strategy: 'substitute', roleModels: models }));
    const detectorAlias = req.spec.selected_models?.detection?.[DETECTOR_ROLE];
    const detector = req.spec.model_configs?.find((config) => config.alias === detectorAlias);
    expect(detector?.inference_parameters).toEqual({ timeout: 500 });
  });
});

describe('buildAnonymizerPreviewRequest', () => {
  it('sends a role reasoning setting in the preview request too', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[REPLACE_ROLE] = { ...models[REPLACE_ROLE], reasoning: { enabled: false } };
    const req = buildAnonymizerPreviewRequest(form({ strategy: 'substitute', roleModels: models }));
    const replaceAlias = req.selected_models?.replace?.[REPLACE_ROLE];
    const replace = req.model_configs?.find((config) => config.alias === replaceAlias);
    expect(replace?.inference_parameters?.extra_body).toEqual({ reasoning: { enabled: false } });
  });

  it('leaves the default model timeout to the preview service', () => {
    const req = buildAnonymizerPreviewRequest(form({ strategy: 'rewrite' }));
    const timeouts = req.model_configs?.map((config) => config.inference_parameters?.timeout);
    expect(timeouts?.length).toBeGreaterThan(0);
    expect(new Set(timeouts)).toEqual(new Set([undefined]));
  });

  it('keeps a timeout the user set on a role', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[REPLACE_ROLE] = {
      modelId: 'nemotron',
      model: 'nvidia/nemotron-3-nano-30b-a3b',
      provider: 'default/nvidia',
      params: { timeout: 900 },
    };
    const req = buildAnonymizerPreviewRequest(form({ strategy: 'substitute', roleModels: models }));
    const replaceAlias = req.selected_models?.replace?.[REPLACE_ROLE];
    const replace = req.model_configs?.find((config) => config.alias === replaceAlias);
    expect(replace?.inference_parameters?.timeout).toBe(900);
  });
});

describe('anonymizerFormSchema', () => {
  const parse = (overrides: Partial<AnonymizerFormData>) =>
    anonymizerFormSchema.safeParse({
      ...getAnonymizerFormDefaults(),
      source: 'https://example.com/data.csv',
      roleModels: roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia'),
      ...overrides,
    });

  it('rejects custom mode with neither labels nor defaults', () => {
    const result = parse({
      entityMode: 'custom',
      includeDefaultEntities: false,
      entityLabels: [],
    });
    expect(result.success).toBe(false);
    expect(result.error?.issues.some((i) => i.path.join('.') === 'entityLabels')).toBe(true);
  });

  it('rejects more preview rows than the server accepts', () => {
    const result = parse({ previewRows: MAX_PREVIEW_ROWS + 1 });
    expect(result.success).toBe(false);
    expect(result.error?.issues.some((i) => i.path.join('.') === 'previewRows')).toBe(true);
    expect(parse({ previewRows: MAX_PREVIEW_ROWS }).success).toBe(true);
  });

  it('accepts custom mode with labels, or with defaults included', () => {
    expect(
      parse({ entityMode: 'custom', includeDefaultEntities: false, entityLabels: ['email'] })
        .success
    ).toBe(true);
    expect(
      parse({ entityMode: 'custom', includeDefaultEntities: true, entityLabels: [] }).success
    ).toBe(true);
  });

  it('accepts the built-in detector sentinel without a model or provider', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[DETECTOR_ROLE] = { modelId: BUILTIN_DETECTOR_VALUE, model: '', provider: '' };
    const result = parse({ roleModels: models });
    expect(result.success).toBe(true);
  });

  it('still requires a model for the detector when it is not the built-in sentinel', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[DETECTOR_ROLE] = { modelId: 'picked', model: '', provider: '' };
    const result = parse({ roleModels: models });
    expect(result.success).toBe(false);
    expect(
      result.error?.issues.some((i) => i.path.join('.') === `roleModels.${DETECTOR_ROLE}.modelId`)
    ).toBe(true);
  });

  it('flags only the model picker for a role that has settings but no model', () => {
    const models = roleModels('nvidia/nemotron-3-nano-30b-a3b', 'default/nvidia');
    models[REPLACE_ROLE] = {
      maxTokensLimit: undefined,
    } as AnonymizerFormData['roleModels'][string];
    const result = parse({ roleModels: models });
    expect(result.success).toBe(false);
    expect(result.error?.issues.map((i) => i.path.join('.'))).toEqual([
      `roleModels.${REPLACE_ROLE}.modelId`,
    ]);
  });
});
