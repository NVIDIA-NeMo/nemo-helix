// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import eslintConfigs from '@eslint/js';
import tanstackConfigs from '@tanstack/eslint-plugin-query';
import tsEslintPlugin from '@typescript-eslint/eslint-plugin';
import tsEslintParser from '@typescript-eslint/parser';
import importPlugin from 'eslint-plugin-import-x';
import hooksPlugin from 'eslint-plugin-react-hooks';
import reactRefresh from 'eslint-plugin-react-refresh';
import eslintReact from '@eslint-react/eslint-plugin';
import unusedImports from 'eslint-plugin-unused-imports';
import globals from 'globals';
import stylistic from '@stylistic/eslint-plugin';
import noOnlyTestsPlugin from 'eslint-plugin-no-only-tests';
import testingLibrary from 'eslint-plugin-testing-library';
import vitest from '@vitest/eslint-plugin';
import tseslint from 'typescript-eslint';

const pathPrefix = '';

const baseLanguageOptions = {
  ecmaVersion: 2022,
  sourceType: 'module',
  parser: tsEslintParser,
  globals: {
    ...globals.browser,
    ...globals.node,
  },
};

const basePlugins = {
  '@typescript-eslint': tsEslintPlugin,
  'unused-imports': unusedImports,
  import: importPlugin,
  '@stylistic': stylistic,
  'no-only-tests': noOnlyTestsPlugin,
  'react-hooks': hooksPlugin,
};

const baseRestrictedSyntax = [
  {
    selector:
      "JSXAttribute[value.type='JSXExpressionContainer'][value.expression.type='Literal'][value.expression.value=true]",
    message: "Omit the explicit '={true}'; use shorthand boolean JSX attribute instead.",
  },
  {
    selector: "JSXAttribute[name.name='style']",
    message: "Avoid inline 'style'; use Tailwind utility classes or KUI component props.",
  },
  // import.meta.env in any form, not just VITE_* reads. Named members such as import.meta.url and
  // import.meta.glob stay allowed.
  ...[
    // import.meta.env
    "MemberExpression[object.type='MetaProperty'][property.name='env']",
    // import.meta['env'], import.meta[key]
    "MemberExpression[object.type='MetaProperty'][computed=true]",
    // import.meta on its own: const { env } = import.meta, const meta = import.meta
    "MetaProperty[meta.name='import']:not(MemberExpression > MetaProperty)",
  ].map((selector) => ({
    selector,
    message:
      "Don't use import.meta.env; read settings through '@nemo/runtime-config' (readEnv, readBaseUrl), adding an explicit helper there for any other value. import.meta.env only sees the build env, not the deployment's settings.",
  })),
];

const dangerMenuItemMessage =
  'Red menu items are reserved for cancel, delete and remove. Pass the action as `cancelAction` or `deleteAction` on ActionsMenu or QuickActionsMenuRoot instead of setting `danger`.';

const deleteActionRestrictedSyntax = [
  {
    selector: "ObjectExpression:has(> Property[key.name='onSelect']) > Property[key.name='danger']",
    message: dangerMenuItemMessage,
  },
  {
    selector: "JSXOpeningElement[name.name=/^(Dropdown|Menu)/] > JSXAttribute[name.name='danger']",
    message: dangerMenuItemMessage,
  },
  {
    selector:
      "ArrayExpression > ObjectExpression:has(> Property[key.name='onSelect']) > Property[key.name=/^(label|children)$/]:matches([value.value=/^(Delete|Remove)\\b/], [value.quasis.0.value.raw=/^(Delete|Remove)\\b/])",
    message:
      'Delete and Remove menu items go in the `deleteAction` prop of ActionsMenu or QuickActionsMenuRoot, which renders them last, in red, below a divider. For DataView rows, render QuickActionsMenuRoot from the rowActionsColumn `cell` (see SafeSynthesizerJobsDataView) and confirm with DeleteConfirmationModal.',
  },
  {
    selector:
      "ArrayExpression > ObjectExpression:has(> Property[key.name='onSelect']) > Property[key.name=/^(label|children)$/]:matches([value.value=/^Cancel\\b/], [value.quasis.0.value.raw=/^Cancel\\b/])",
    message:
      'Cancel menu items go in the `cancelAction` prop of ActionsMenu or QuickActionsMenuRoot, which renders them in red, below a divider and above Delete. Confirm with CancelConfirmationModal.',
  },
];

// A row that opens a page should name the page, so hovering the row can prefetch its code. Tables
// that also pass a `get…Href` prop (getRowHref, getModelHref) already name it.
const rowLinkRestrictedSyntax = [
  {
    selector:
      "JSXOpeningElement:not(:has(> JSXAttribute[name.name=/^get\\w*Href$/])) > JSXAttribute[name.name='onRowClick'] CallExpression[callee.name=/^(navigate|openRow)$/]",
    message:
      'A row that opens a page should use `useRowLinks((row) => href)` from @nemo/common/src/hooks/useRowNavigation and spread the result onto the data view, so hovering the row prefetches the page and Cmd-click opens a new tab. If the click does more than open the page, keep onRowClick and also pass `getRowHref`.',
  },
];

const deleteModalRestrictedSyntax = [
  {
    selector:
      "JSXOpeningElement[name.name=/Modal$/]:not([name.name='DeleteConfirmationModal']) > JSXAttribute[name.name=/^(title|slotHeading|submitButtonText)$/]:matches([value.value=/^(Delete|Remove)\\b/], [value.expression.value=/^(Delete|Remove)\\b/], [value.expression.quasis.0.value.raw=/^(Delete|Remove)\\b/])",
    message:
      'Confirm a delete or remove with DeleteConfirmationModal, passing `entity`, `ids` and a one-sentence `description`. It generates the heading, button and toasts.',
  },
];

const cancelModalRestrictedSyntax = [
  {
    selector:
      "JSXOpeningElement[name.name=/Modal$/]:not([name.name='CancelConfirmationModal']) > JSXAttribute[name.name=/^(title|slotHeading|submitButtonText)$/]:matches([value.value=/^Cancel\\b/], [value.expression.value=/^Cancel\\b/], [value.expression.quasis.0.value.raw=/^Cancel\\b/])",
    message:
      'Confirm a cancel with CancelConfirmationModal, passing `entity`, `id` and a one-sentence `description`. It generates the heading and button.',
  },
];

const baseRules = {
  ...hooksPlugin.configs.recommended.rules,
  '@stylistic/padding-line-between-statements': [
    'error',
    { blankLine: 'always', prev: 'import', next: '*' },
    { blankLine: 'any', prev: 'import', next: 'import' },
  ],
  '@typescript-eslint/no-unused-vars': 'off',
  // Inline `type` keeps mixed type/value imports on one line, which no-duplicate-imports requires
  '@typescript-eslint/consistent-type-imports': [
    'error',
    {
      prefer: 'type-imports',
      fixStyle: 'inline-type-imports',
      // Allow `typeof import('...')`, used by vi.mock/importOriginal in tests
      disallowTypeAnnotations: false,
    },
  ],
  '@typescript-eslint/no-import-type-side-effects': 'error',
  'import/extensions': [
    'error',
    'never',
    {
      // Enable mjs import extensions from packages (like openai)
      mjs: 'ignorePackages',
      png: 'always',
      svg: 'always',
      css: 'always',
      md: 'always',
    },
  ],
  'import/order': [
    'error',
    {
      'newlines-between': 'always',
      groups: [['builtin', 'external'], 'internal', ['parent', 'sibling', 'index']],
      pathGroups: [
        {
          pattern: '@/**',
          group: 'internal',
        },
      ],
      alphabetize: {
        order: 'asc',
        caseInsensitive: true,
      },
    },
  ],
  'no-console': ['error', { allow: ['warn', 'error'] }],
  'no-duplicate-imports': 'error',
  'no-only-tests/no-only-tests': 'error',
  'unused-imports/no-unused-imports': 'error',
  'unused-imports/no-unused-vars': 'error',
  '@stylistic/jsx-curly-brace-presence': ['error', { props: 'never', children: 'never' }],
  'no-restricted-syntax': [
    'error',
    ...baseRestrictedSyntax,
    ...deleteActionRestrictedSyntax,
    ...deleteModalRestrictedSyntax,
    ...cancelModalRestrictedSyntax,
    ...rowLinkRestrictedSyntax,
  ],
};

const relativeImportPattern = {
  regex: '^\\.{1,2}(?:/|$)',
  message: 'Use the @studio/* or @nemo/common/src/* alias instead of a relative import.',
};

const dataViewInternalPattern = {
  regex: '^@nemo/common/src/components/DataView/internal(?:/|$)',
  message: "Import from '@nemo/common/src/components/DataView' instead of its internal folder.",
};

const kuiSubpathPattern = {
  regex: '^@nvidia/foundations-react-core/(?!lib$)',
  message:
    "Import from '@nvidia/foundations-react-core' instead of a subpath. Studio shares only the package root, so a subpath loads a second copy of KUI whose context the rest of the app can't read.",
};

const vitestImportPath = {
  name: 'vitest',
  message:
    "Do not import runtime values from 'vitest'. Test APIs are exposed as globals via `globals: true` in the shared vitest config (vi, describe, it, expect, beforeEach, afterEach). Type-only imports (e.g. `import type { Mock } from 'vitest'`) are allowed.",
  allowTypeImports: true,
};

const routerLinkImportPath = {
  name: 'react-router',
  importNames: ['Link', 'NavLink'],
  message:
    "Import Link and NavLink from '@nemo/common/src/components/PrefetchLink' instead. They load the page's code when the link is hovered or focused.",
};

const ignores = [
  `${pathPrefix}packages/studio/dist`,
  `${pathPrefix}packages/studio/public/vendor`,
  `${pathPrefix}packages/studio/playwright-report`,
  `${pathPrefix}packages/studio/test-results`,
  `${pathPrefix}packages/studio/.test-reports`,
  `${pathPrefix}packages/sdk/generated/**`,
  `${pathPrefix}packages/common/plugin-types/**`,
  `${pathPrefix}packages/storybook/public/mockServiceWorker.js`,
  `${pathPrefix}demo-notebook/**`,
];

const configs = [
  {
    ignores,
  },
  eslintConfigs.configs.recommended,
  {
    // New in eslint 10 recommended; pre-existing code violates them
    rules: {
      'no-useless-assignment': 'off',
      'preserve-caught-error': 'off',
    },
  },
  {
    rules: {
      curly: ['error', 'all'],
    },
  },
  {
    ...reactRefresh.configs.vite,
    files: ['packages/studio/**/*.{jsx,tsx}'],
  },
  ...tseslint.configs.recommended,
  {
    files: ['*'],
    languageOptions: baseLanguageOptions,
  },
  {
    files: [`${pathPrefix}packages/common/**/*.ts`, `${pathPrefix}packages/common/**/*.tsx`],
    plugins: {
      ...basePlugins,
      '@eslint-react': eslintReact,
    },
    rules: {
      ...baseRules,
      'import/no-default-export': 'error',
      'no-restricted-imports': [
        'error',
        { paths: [routerLinkImportPath], patterns: [relativeImportPattern] },
      ],
    },
    languageOptions: baseLanguageOptions,
  },
  {
    files: [`${pathPrefix}packages/studio/**/*.ts`, `${pathPrefix}packages/studio/**/*.tsx`],
    plugins: {
      ...basePlugins,
      '@eslint-react': eslintReact,
      'react-hooks': hooksPlugin,
      '@tanstack/eslint-plugin-query': tanstackConfigs,
    },
    rules: {
      ...hooksPlugin.configs.recommended.rules,
      ...baseRules,
      'import/no-default-export': 'error',
      'no-console': 'error',
      'no-restricted-imports': [
        'error',
        { paths: [routerLinkImportPath], patterns: [relativeImportPattern] },
      ],
    },
    languageOptions: baseLanguageOptions,
  },
  {
    files: [`${pathPrefix}**/*.{test,spec}.{js,jsx,ts,tsx}`],
    plugins: { vitest },
    rules: {
      'vitest/consistent-test-filename': ['error', { pattern: '.*\\.test\\.[jt]sx?$' }],
    },
  },
  // Scoped to src/ because e2e tests use Playwright's test(), not it()
  {
    files: [`${pathPrefix}**/src/**/*.{test,spec}.{js,jsx,ts,tsx}`],
    plugins: {
      vitest,
      ...testingLibrary.configs['flat/react'].plugins,
    },
    rules: {
      ...testingLibrary.configs['flat/react'].rules,
      'vitest/consistent-test-it': ['error', { fn: 'it' }],
      'testing-library/no-debugging-utils': 'error',
      'no-restricted-imports': ['error', { paths: [vitestImportPath] }],
    },
  },
  // The prefetching links wrap React Router's own. The side nav's rows prefetch through their own
  // `prefetch`, so they keep the plain NavLink. Shared test helpers mock `react-router` as a whole.
  {
    files: [
      `${pathPrefix}packages/common/src/components/PrefetchLink/index.tsx`,
      `${pathPrefix}packages/studio/src/components/Layouts/NavigationDrawer/**/*.tsx`,
      `${pathPrefix}packages/studio/src/tests/**/*.{ts,tsx}`,
    ],
    rules: {
      'no-restricted-imports': ['error', { patterns: [relativeImportPattern] }],
    },
  },
  // Re-merge the alias rule into common/studio tests, since the block above replaces no-restricted-imports
  {
    files: [`${pathPrefix}packages/{common,studio}/src/**/*.{test,spec}.{ts,tsx}`],
    rules: {
      'no-restricted-imports': [
        'error',
        { paths: [vitestImportPath], patterns: [relativeImportPattern] },
      ],
    },
  },
  {
    files: [`${pathPrefix}packages/{common,studio}/**/*.{ts,tsx}`],
    ignores: [
      `${pathPrefix}packages/common/src/components/DataView/index.ts`,
      `${pathPrefix}packages/common/src/components/DataView/internal/**`,
      `${pathPrefix}packages/common/src/components/StudioDataView/components/ReorderableTableContent/**`,
    ],
    rules: {
      '@typescript-eslint/no-restricted-imports': [
        'error',
        { patterns: [dataViewInternalPattern, kuiSubpathPattern] },
      ],
    },
  },
  // These files may import DataView's internal folder
  {
    files: [
      `${pathPrefix}packages/common/src/components/DataView/index.ts`,
      `${pathPrefix}packages/common/src/components/StudioDataView/components/ReorderableTableContent/**/*.{ts,tsx}`,
    ],
    rules: {
      '@typescript-eslint/no-restricted-imports': ['error', { patterns: [kuiSubpathPattern] }],
    },
  },
  // Storybook story files: allow default export for CSF meta
  {
    files: [`${pathPrefix}**/*.stories.@(ts|tsx)`],
    rules: {
      ...baseRules,
      'import/no-default-export': 'off',
    },
  },
  {
    files: [`${pathPrefix}packages/common/src/components/ActionsMenu/index.tsx`],
    rules: {
      'no-restricted-syntax': ['error', ...baseRestrictedSyntax],
    },
  },
  {
    files: [`${pathPrefix}packages/common/src/components/CancelConfirmationModal/index.tsx`],
    rules: {
      'no-restricted-syntax': [
        'error',
        ...baseRestrictedSyntax,
        ...deleteActionRestrictedSyntax,
        ...deleteModalRestrictedSyntax,
      ],
    },
  },
];

const allRulesOff = Object.fromEntries(
  configs.flatMap(({ rules }) => Object.keys(rules ?? {})).map((rule) => [rule, 'off'])
);

export default [
  ...configs,
  // A copy of Kaizen's DataView: only check that it shares Studio's KUI
  {
    files: [`${pathPrefix}packages/common/src/components/DataView/internal/**/*.{ts,tsx}`],
    rules: {
      ...allRulesOff,
      '@typescript-eslint/no-restricted-imports': ['error', { patterns: [kuiSubpathPattern] }],
    },
  },
];
