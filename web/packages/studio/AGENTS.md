<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# UI Package Agent Instructions

## About This Package

- Main React frontend application for NeMo Studio
- Built with React 18, TypeScript, Vite
- Handles user interfaces for model customization, evaluation, and deployment
- Integrates with backend APIs through generated SDK clients

## Design System

- **Use NVIDIA Foundations React as the primary design system** — preferred over custom components
- NVIDIA Foundations React provides consistent styling, accessibility, and user experience patterns
- Follow NVIDIA Foundations React's design tokens and theming system for consistent visual design
- Leverage NVIDIA Foundations React's built-in accessibility features and ARIA patterns

## Key Dependencies

- **NVIDIA Foundations React** (@nvidia/foundations-react-core) — Primary component library
- **TanStack Query** — Data fetching and caching
- **React Hook Form + Zod** — Form handling and validation
- **React Router 6** — Client-side routing

## Import Path Rules

- **Never use relative imports** — always use absolute imports
- Import path mappings:
  - `@studio/` → `packages/studio/src/`
  - `@e2e-tests/` → `packages/studio/e2e-tests/`
- Other local packages are imported via pnpm workspaces

### KUI v1 Select: always wrap items in SelectListbox

In KUI v1, `SelectContent` is a transparent popover host — it has no background.
Background, border, and shadow come from `SelectListbox` → `MenuRoot` internally.

**Required pattern:**

```tsx
<SelectContent>
  <SelectListbox>
    <SelectItem value="a">A</SelectItem>
  </SelectListbox>
</SelectContent>
```

Wrong — transparent dropdown:

```tsx
<SelectContent>
  <SelectItem value="a">A</SelectItem> {/* no SelectListbox = no background */}
</SelectContent>
```

Exception: call sites that fill SelectContent with custom children containing their
own background (e.g. a sticky Block with bg-surface) are fine as-is.

### Delete and remove menu items

- Pass the Delete or Remove option as `deleteAction` on `ActionsMenu` or `QuickActionsMenuRoot`. It renders last, in red, below a divider. Never add it to `actions` or `rowActions`, and never set `danger` on a menu item.
- In a DataView, override the `rowActionsColumn` `cell` to render `QuickActionsMenuRoot` (see `SafeSynthesizerJobsDataView`).
- Confirm with `DeleteConfirmationModal`, passing `entity`, `ids` and a one-sentence `description`.
- For a Remove (taking an item out of a group without deleting it), pass `label: 'Remove'` on `deleteAction` and `verb="remove"` on `DeleteConfirmationModal`. Both default to Delete.

```tsx
<QuickActionsMenuRoot
  actions={[{ label: 'Edit', onSelect: openEdit }]}
  deleteAction={{ onSelect: () => setToDelete(row.original) }}
/>
```

ESLint (`no-restricted-syntax` in `web/eslint.config.js`) fails on a Delete/Remove entry in an item array and on `danger` in a menu.

### Delete confirmations

- Confirm every delete or remove with `DeleteConfirmationModal`. Don't build one from `ConfirmationModal`, `FormModal` or `Modal`.
- Pass `entity` (singular, lowercase except product names, e.g. "Data Designer job"), `ids` (the names shown to the user) and a one-sentence `description` that names the consequence, e.g. "The agent and all of its deployments are deleted and can't be restored." Pass `entityPlural` when adding "s" is wrong.
- The heading ("Delete model 'x'?", or "Delete 3 models?" with a list of the first 3 ids), the button and the toasts are generated, and Cancel gets the initial focus. Don't pass a title, write "Are you sure…?" copy, or ask the user to type a name to confirm.
- Throw from `onDelete` instead of toasting your own error, so the modal shows one error toast with the API detail. Override `successText` only when the delete is asynchronous, e.g. "Started deleting deployment 'x'.".
- When the selection can change while the dialog is open (bulk bars, explorers), snapshot the items when it opens.

ESLint (`no-restricted-syntax`) fails on a modal other than `DeleteConfirmationModal` whose `title`, `slotHeading` or `submitButtonText` starts with Delete or Remove.

### Menu item icons

Menu items are text only, with three exceptions:

- A create action ("New …", "Create …", "Add …") may lead with the `Add` icon so it stands out, e.g. New Workspace in `WorkspaceDropdown`.
- An item that names a provider or brand may show its logo.
- A `StatusDot` may lead an item that represents a status, e.g. a deployment.

Don't add icons to any other item (Edit, Download, Clone, Cancel, Delete, …), whether through `icon` on `ActionMenuItem` or `slotStart` on `DropdownItem` and `MenuItem`.

### Cancel menu items

- Pass the Cancel option for a job as `cancelAction` on `ActionsMenu` or `QuickActionsMenuRoot`. It renders in red, below the divider and above Delete. Never add it to `actions` or `rowActions`.
- Pass `cancelAction` only while the job can be cancelled (`CJobCancellableStatuses`), and `deleteAction` only once it has finished or while it is `creation_pending` (`CJobDeletableStatuses`): the jobs service rejects deleting a running job with a 409. Known exception: a `created` job with no current attempt is in `CJobCancellableStatuses`, but the service rejects cancelling it with a 409, so confirming does not stop it.
- The label defaults to "Cancel". A custom label must start with Cancel, e.g. `label: 'Cancel Job'`.
- A table whose only row action is Cancel keeps the inline `CancelJobButton` instead of a one-item menu (see `JobsDataView`).

```tsx
<QuickActionsMenuRoot
  actions={[{ label: 'Clone', onSelect: clone }]}
  cancelAction={isCancellable ? { onSelect: () => setShowCancelModal(true) } : undefined}
  deleteAction={isDeletable ? { onSelect: () => setShowDeleteModal(true) } : undefined}
/>
```

ESLint (`no-restricted-syntax` in `web/eslint.config.js`) fails on a Cancel entry with a string label and `onSelect` in an item array.

### Cancel confirmations

- Confirm every cancel with `CancelConfirmationModal`. Don't build one from `ConfirmationModal`, `FormModal` or `Modal`.
- Pass `entity` (singular, lowercase except product names, e.g. "Data Designer job"), `id` (the name shown to the user) and a one-sentence `description`. For a platform job, use `CANCEL_JOB_DESCRIPTION`.
- The heading ("Cancel Data Designer job 'x'?") and the button ("Cancel Data Designer Job") are generated, and the dismiss button gets the initial focus.
- Throw from `onCancel` instead of toasting your own error, so a failure closes the modal with one error toast that shows the API detail. The modal shows no success toast: announce the result from the mutation, e.g. with `useAnnounceCancellation`.

ESLint (`no-restricted-syntax`) fails on a modal other than `CancelConfirmationModal` whose `title`, `slotHeading` or `submitButtonText` starts with Cancel.

### Routes and query params

The path says what the page shows; query params say how it is shown. If dropping the query string would land the user on a different page, that state belongs in the path.

- **Path:** entities, tabs with their own content, create flows and their steps. Use `~new` for a create page that sits beside a `:name` route, so it can't shadow an entity named `new`.
- **Query param:** filters, sort, page, search, another view of the same data (`?view=spans`), a selected or compared item (`?spanId=`), and form prefill (`?model=`).
- **Component state:** anything not worth sharing or restoring on reload.
- Don't add a param whose meaning depends on another param, or a one-shot param that an effect reads and strips. Open a modal from a link by giving it a route (see `agentsNew`).
- Build URLs with the helpers in `routes/utils.ts`. When a URL changes, redirect the old one (see `legacyRedirect.ts`).

### Rows that open a page

A table row that opens another page names that page, so hovering or focusing the row starts loading its code. Use `useRowLinks` from `@nemo/common/src/hooks/useRowNavigation` and spread the result onto the data view; the click also opens a new tab on Cmd, Ctrl, or middle click.

```tsx
const rowLinks = useRowLinks((row: EvaluateJob) =>
  row.name ? getEvaluationResultDetailsRoute(workspace, row.name) : undefined
);

<StudioDataView<EvaluateJob>
  {...rowLinks}
  dataViewState={dataViewState}
  makeColumns={makeColumns}
/>;
```

- When the click does more than open the page, such as priming the detail query (see `VirtualModelsDataView`), keep `onRowClick` and also pass `getRowHref`.
- When the parent page decides where a row goes, take an href prop instead of a click callback and pass it to `useRowLinks` (see `getAgentRowHref` on `AgentsTable`). Take a click callback too only when the parent's click does more than open the page, and pass the href on as `getRowHref` (see `getModelHref` on `CustomModelsDataView`).
- A row that opens a panel on the current page, such as Deployments, needs neither.

ESLint (`no-restricted-syntax` in `web/eslint.config.js`) fails on `navigate` or `openRow` inside an `onRowClick` when the element passes no `get…Href` prop.
