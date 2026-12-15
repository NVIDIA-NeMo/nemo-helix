// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { MarkdownContent } from '@nemo/common/src/components/MarkdownContent';
import { fireEvent, render, screen } from '@testing-library/react';
import type { MockInstance } from 'vitest';

describe('MarkdownContent', () => {
  describe('basic rendering', () => {
    it('renders plain prose text', () => {
      render(<MarkdownContent content="Hello world" />);
      expect(screen.getByText('Hello world')).toBeInTheDocument();
    });

    it('renders headings as semantic h1/h2 elements', () => {
      render(<MarkdownContent content={'# Big Title\n\n## Subtitle'} />);
      expect(screen.getByRole('heading', { level: 1, name: 'Big Title' })).toBeInTheDocument();
      expect(screen.getByRole('heading', { level: 2, name: 'Subtitle' })).toBeInTheDocument();
    });

    it('supports GFM tables (proves remark-gfm is wired)', () => {
      const content = '| Col A | Col B |\n| --- | --- |\n| a1 | b1 |';
      render(<MarkdownContent content={content} />);
      expect(screen.getByRole('columnheader', { name: 'Col A' })).toBeInTheDocument();
      expect(screen.getByRole('cell', { name: 'a1' })).toBeInTheDocument();
    });

    it('wraps the markdown in KUI TextContent', () => {
      render(<MarkdownContent content="Hello world" className="extra" />);
      // eslint-disable-next-line testing-library/no-node-access -- the TextContent wrapper has no role or text of its own
      expect(screen.getByText('Hello world').parentElement).toHaveClass('nv-text-content', 'extra');
    });

    it('renders prose elements without per-element typography classes', () => {
      render(<MarkdownContent content={'# Title\n\nSome text.\n\n- one\n- two\n\n1. first'} />);
      const prose = [
        screen.getByRole('heading', { level: 1, name: 'Title' }),
        screen.getByText('Some text.'),
        ...screen.getAllByRole('list'),
        ...screen.getAllByRole('listitem'),
      ];
      expect(prose).toHaveLength(7);
      prose.forEach((element) => expect(element).not.toHaveAttribute('class'));
    });

    it('renders GFM tables as KUI table primitives with column alignment', () => {
      const content = '| Left | Right |\n| :--- | ---: |\n| a1 | b1 |';
      render(<MarkdownContent content={content} />);
      expect(screen.getByRole('table')).toHaveClass('nv-table-root');
      expect(screen.getByRole('columnheader', { name: 'Right' })).toHaveClass(
        'nv-table--align-right'
      );
      expect(screen.getByRole('cell', { name: 'b1' })).toHaveClass('nv-table-data-cell');
    });
  });

  describe('links', () => {
    it('opens external links in a new tab with rel="noopener noreferrer"', () => {
      render(<MarkdownContent content="See [the docs](https://example.com)." />);
      const link = screen.getByRole('link', { name: 'the docs' });
      expect(link).toHaveAttribute('href', 'https://example.com');
      expect(link).toHaveAttribute('target', '_blank');
      expect(link.getAttribute('rel')).toMatch(/noopener/);
      expect(link.getAttribute('rel')).toMatch(/noreferrer/);
    });

    it('keeps same-page links in the current tab', () => {
      render(<MarkdownContent content={'[Jump](#usage)\n\n## Usage'} />);
      const link = screen.getByRole('link', { name: 'Jump' });
      expect(link).toHaveAttribute('href', '#usage');
      expect(link).not.toHaveAttribute('target');
      expect(link).not.toHaveAttribute('rel');
    });
  });

  describe('in-page anchors', () => {
    let scrollIntoView: MockInstance<HTMLElement['scrollIntoView']>;

    beforeEach(() => {
      scrollIntoView = vi
        .spyOn(HTMLElement.prototype, 'scrollIntoView')
        .mockImplementation(() => {});
      window.history.replaceState(null, '', '/');
    });

    afterEach(() => {
      scrollIntoView.mockRestore();
      window.history.replaceState(null, '', '/');
    });

    it('gives headings GitHub-style slug ids', () => {
      render(<MarkdownContent content={'## Getting Started\n\n### API & SDK'} />);
      expect(screen.getByRole('heading', { name: 'Getting Started' })).toHaveAttribute(
        'id',
        'getting-started'
      );
      expect(screen.getByRole('heading', { name: 'API & SDK' })).toHaveAttribute('id', 'api--sdk');
    });

    it('keeps anchor targets clear of the top edge via the TextContent wrapper', () => {
      render(<MarkdownContent content="## Usage" />);
      const heading = screen.getByRole('heading', { name: 'Usage' });
      expect(heading).toHaveAttribute('id', 'usage');
      // eslint-disable-next-line testing-library/no-node-access -- the TextContent wrapper has no role or text of its own
      expect(heading.parentElement).toHaveClass('nv-text-content', '[&_[id]]:scroll-mt-6');
    });

    it('scrolls to the target and updates the hash without navigating', () => {
      render(<MarkdownContent content={'[Jump](#getting-started)\n\n## Getting Started'} />);
      const heading = screen.getByRole('heading', { name: 'Getting Started' });

      const notCancelled = fireEvent.click(screen.getByRole('link', { name: 'Jump' }));

      expect(notCancelled).toBe(false); // default navigation was prevented
      expect(scrollIntoView).toHaveBeenCalledTimes(1);
      expect(scrollIntoView.mock.contexts[0]).toBe(heading);
      expect(window.location.hash).toBe('#getting-started');
    });

    it('moves keyboard focus to the target without adding it to the tab order', () => {
      render(<MarkdownContent content={'[Jump](#getting-started)\n\n## Getting Started'} />);
      const heading = screen.getByRole('heading', { name: 'Getting Started' });

      fireEvent.click(screen.getByRole('link', { name: 'Jump' }));

      expect(heading).toHaveFocus();
      expect(heading).toHaveAttribute('tabindex', '-1');
    });

    it('leaves modified clicks to the browser', () => {
      render(<MarkdownContent content={'[Jump](#getting-started)\n\n## Getting Started'} />);
      fireEvent.click(screen.getByRole('link', { name: 'Jump' }), { metaKey: true });
      expect(scrollIntoView).not.toHaveBeenCalled();
    });

    it('scrolls to the location hash once content renders', () => {
      window.history.replaceState(null, '', '/#getting-started');
      const { rerender } = render(<MarkdownContent content="Loading…" />);
      expect(scrollIntoView).not.toHaveBeenCalled();

      rerender(<MarkdownContent content={'Intro\n\n## Getting Started'} />);
      expect(scrollIntoView).toHaveBeenCalledTimes(1);
      expect(scrollIntoView.mock.contexts[0]).toBe(
        screen.getByRole('heading', { name: 'Getting Started' })
      );

      // Unrelated re-renders don't scroll again for the same hash.
      rerender(<MarkdownContent content={'Intro edited\n\n## Getting Started'} />);
      expect(scrollIntoView).toHaveBeenCalledTimes(1);
    });

    it('only resolves targets inside its own container', () => {
      render(
        <>
          <h2 id="usage">Studio chrome</h2>
          <MarkdownContent content="[Jump](#usage)" />
        </>
      );
      const notCancelled = fireEvent.click(screen.getByRole('link', { name: 'Jump' }));

      // The click is still swallowed so the browser can't jump to the outside id.
      expect(notCancelled).toBe(false);
      expect(scrollIntoView).not.toHaveBeenCalled();
      expect(window.location.hash).toBe('');
    });

    it('keeps the hash unchanged for same-page links without a target', () => {
      render(<MarkdownContent content="[Nowhere](#missing) and [Top](#)" />);

      expect(fireEvent.click(screen.getByRole('link', { name: 'Nowhere' }))).toBe(false);
      expect(fireEvent.click(screen.getByRole('link', { name: 'Top' }))).toBe(false);
      expect(scrollIntoView).not.toHaveBeenCalled();
      expect(window.location.hash).toBe('');
    });

    it('scrolls again when the target is remounted for the same hash', () => {
      window.history.replaceState(null, '', '/#getting-started');
      const { rerender } = render(<MarkdownContent content={'Intro\n\n## Getting Started'} />);
      expect(scrollIntoView).toHaveBeenCalledTimes(1);

      rerender(<MarkdownContent content="Loading…" />);
      rerender(<MarkdownContent content={'Intro\n\n## Getting Started'} />);
      expect(scrollIntoView).toHaveBeenCalledTimes(2);
    });

    it('keeps footnote ids so footnote links resolve', () => {
      render(<MarkdownContent content={'Claim.[^1]\n\n[^1]: Source.'} />);
      const ref = screen.getByRole('link', { name: '1' });
      const targetId = ref.getAttribute('href')?.slice(1);
      expect(targetId).toBeTruthy();

      fireEvent.click(ref);
      expect(scrollIntoView).toHaveBeenCalledTimes(1);
      // The element scrolled to is the footnote definition, i.e. its id survived rendering.
      expect(scrollIntoView.mock.contexts[0]).toHaveAttribute('id', targetId);
    });
  });

  describe('code blocks', () => {
    it('uses light and dark grey backgrounds for fenced code', () => {
      render(<MarkdownContent content={'```typescript\nconst value = 1;\n```'} />);

      expect(screen.getByTestId('nv-code-snippet-code')).toHaveClass(
        '!bg-gray-050',
        'dark:!bg-gray-900'
      );
    });

    it('uses light and dark grey backgrounds with prose font for inline code', () => {
      render(<MarkdownContent content="Use `const value = 1` inline." />);

      expect(screen.getByTestId('nv-code-snippet-code')).toHaveClass(
        '!bg-gray-050',
        'dark:!bg-gray-900',
        '!rounded',
        '!font-sans'
      );
    });
  });

  describe('blockquotes', () => {
    it('renders a plain blockquote when no callout marker is present', () => {
      render(<MarkdownContent content="> A regular quote." />);
      expect(screen.getByRole('blockquote')).toHaveTextContent('A regular quote.');
      // Plain blockquotes take their styles from TextContent.
      expect(screen.getByRole('blockquote')).not.toHaveAttribute('class');
      // No callout label rendered.
      expect(screen.queryByText(/^(Note|Tip|Important|Warning|Caution)$/)).not.toBeInTheDocument();
    });

    it('does not treat a marker that appears later in the body as a callout', () => {
      render(<MarkdownContent content="> Some text and then [!NOTE] in the middle." />);
      // No callout label — marker is not at the start of the first paragraph.
      expect(screen.queryByText('Note')).not.toBeInTheDocument();
      // The literal marker text is preserved in the rendered prose.
      expect(screen.getByText(/Some text and then \[!NOTE\] in the middle/)).toBeInTheDocument();
    });
  });

  describe('callouts', () => {
    const cases = [
      { kind: 'NOTE', label: 'Note' },
      { kind: 'TIP', label: 'Tip' },
      { kind: 'IMPORTANT', label: 'Important' },
      { kind: 'WARNING', label: 'Warning' },
      { kind: 'CAUTION', label: 'Caution' },
    ];

    it.each(cases)(
      'renders [!$kind] as a $label callout with the marker stripped from the body',
      ({ kind, label }) => {
        const body = `${label} body text.`;
        render(<MarkdownContent content={`> [!${kind}]\n> ${body}`} />);

        // Foundations-styled label appears.
        expect(screen.getByText(label)).toBeInTheDocument();
        // Body content is rendered after marker stripping.
        expect(screen.getByText(body)).toBeInTheDocument();
        // The `[!KIND]` marker itself is not part of the rendered text.
        expect(screen.queryByText(new RegExp(`\\[!${kind}\\]`))).not.toBeInTheDocument();
      }
    );
  });

  describe('images', () => {
    it('renders a markdown image by default', () => {
      render(<MarkdownContent content="![alt text](https://example.com/pic.png)" />);
      const img = screen.getByRole('img', { name: 'alt text' });
      expect(img).toHaveAttribute('src', 'https://example.com/pic.png');
    });

    it('drops markdown images when disableImages is set (untrusted content, CWE-200)', () => {
      render(
        <MarkdownContent
          content="before ![alt text](https://attacker.example/track.png) after"
          disableImages
        />
      );
      // No <img> is emitted, so the viewer's browser never fetches the remote src.
      expect(screen.queryByRole('img')).not.toBeInTheDocument();
      // Surrounding markdown still renders.
      expect(screen.getByText(/before/)).toBeInTheDocument();
      expect(screen.getByText(/after/)).toBeInTheDocument();
    });
  });
});
