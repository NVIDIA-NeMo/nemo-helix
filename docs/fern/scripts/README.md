<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Fern scripts

Run these from the **repository root**. For local development, use `uv run` — dependencies are resolved via the workspace `pyproject.toml`.

`requirements.txt` in this directory lists the direct Python dependencies for CI or other `pip install -r` workflows.

## `ipynb-to-fern-json.py`

Converts Jupyter notebooks to the JSON/TS format consumed by
`fern/components/NotebookViewer.tsx`. Pulled from
[NVIDIA-NeMo/DataDesigner](https://github.com/NVIDIA-NeMo/DataDesigner/blob/main/fern/scripts/ipynb-to-fern-json.py).

### Run

```bash
uv run python docs/fern/scripts/ipynb-to-fern-json.py \
  docs/customizer/tutorials/sft-customization-job.ipynb \
  -o docs/fern/components/notebooks/sft-customization-job.json
```

Writes both `<name>.json` (canonical data) and `<name>.ts` (default-export wrapper
that MDX imports). Re-run whenever the source `.ipynb` changes.

`npm run validate-notebook-viewer` (part of `npm run check`) fails if a
NotebookViewer registry entry is missing its generated `.ts` / `.json` pair.

### MDX usage

After writing the `.ts` module, register it in `fern/components/NotebookViewer.tsx`
(import + entry in the `notebooks` map). Pages outside `docs/fern/` can't use
`@/` imports, so the registry pattern is required.

```mdx
<NotebookViewer name="sft-customization-job" />
```

Do not hand-maintain Colab URLs in MDX. `sync-colab-links.mjs` derives them from
adjacent `.ipynb` files during Fern preparation.

## `sync-colab-links.mjs`

Keeps notebook actions consistent across Fern docs:

- Inline MDX pages with an adjacent `.ipynb` get a top-of-page button for
  running in Colab.
- `NotebookViewer` wrapper pages with an adjacent `.ipynb` get a generated
  `colabUrl` prop so the viewer renders the same action.
- Pages without an adjacent `.ipynb` do not get generated notebook actions.

`npm run prepare` runs this hook automatically. For `Latest`, generated URLs point at
`main` by default, or at the current `release/*` ref when preparing docs from a
release branch. `materialize-release-versions.mjs` also runs the hook over each
release snapshot with its source release branch, regardless of preview status.
Tags determine preview status only; they do not supply snapshot content.

To run it directly:

```bash
npm --prefix docs/fern run sync:colab-links
npm --prefix docs/fern run check:colab-links
node docs/fern/scripts/sync-colab-links.mjs --docs-root docs --ref release/0.6
```

## `ipynb-to-mdx.py`

Converts Jupyter notebooks to **inline Fern MDX** using `nemo_nb` (`NotebookConverter`,
same engine as `nemo-nb to-sphinx-md`). Post-processes for Fern frontmatter, MDX
comments (`{/* */}`, since MDX does not parse `<!-- -->`), and canonical
`/documentation/...` internal links. The notebook's H1 is dropped in favor of the
frontmatter title. The converter writes no Colab button; run `sync-colab-links.mjs`
afterwards to add it back.

### Run MDX conversion

```bash
uv run python docs/fern/scripts/ipynb-to-mdx.py --all-customizer-tutorials
node docs/fern/scripts/sync-colab-links.mjs
```

Every `.mdx` generated from a notebook is listed in `CUSTOMIZER_TUTORIALS` or
`DATA_DESIGNER_TUTORIALS`; add new tutorials there so the bulk run keeps them in sync.

Or a single notebook:

```bash
uv run python docs/fern/scripts/ipynb-to-mdx.py \
  docs/customizer/tutorials/sft-customization-job.ipynb \
  -o docs/customizer/tutorials/sft-customization-job.mdx \
  --title "Full SFT Customization"
```

Re-run whenever the source `.ipynb` changes.

## `run_notebooks.py`

Runs the source notebook for a Fern `.mdx` page using `nemo_nb` marker semantics:
the source notebook must have `@nemo-nb: process`, and `@nemo-nb: skip-test`
opts it out of execution. When given a Fern `.mdx` page, the runner resolves the
adjacent source `.ipynb` or the notebook linked from the Colab URL.

Dry-run notebook selection:

```bash
uv run python docs/fern/scripts/run_notebooks.py \
  --dry-run \
  docs/customizer/tutorials/sft-customization-job.mdx
```

Execute Python cells only (default):

```bash
uv run python docs/fern/scripts/run_notebooks.py \
  docs/customizer/tutorials/sft-customization-job.mdx
```

Execute through Make:

```bash
make docs-run-notebook DOCS_PATH=docs/customizer/tutorials/sft-customization-job.mdx
make docs-run-notebook DOCS_PATH=docs/customizer/tutorials/sft-customization-job.mdx ARGS=--dry-run
```
