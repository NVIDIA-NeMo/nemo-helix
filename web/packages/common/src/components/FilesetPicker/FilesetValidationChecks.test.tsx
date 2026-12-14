// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetValidationChecks } from '@nemo/common/src/components/FilesetPicker/FilesetValidationChecks';
import type {
  FilesetCheckResult,
  FilesetCheckState,
} from '@nemo/common/src/components/FilesetPicker/validationTypes';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const result = (id: string, state: FilesetCheckState, optional = false): FilesetCheckResult => ({
  check: { id, rule: `${id} rule`, remedy: `${id} remedy`, optional, run: () => true },
  state,
});

describe('FilesetValidationChecks', () => {
  it('renders nothing when the form has no checks', () => {
    const { container } = render(<FilesetValidationChecks status="idle" results={[]} />);

    expect(container).toBeEmptyDOMElement();
  });

  it('replaces the list with one hourglass status line while checking', () => {
    render(
      <FilesetValidationChecks
        status="checking"
        results={[result('a', 'not-checked'), result('b', 'not-checked')]}
      />
    );

    expect(screen.getByRole('status')).toHaveTextContent('Checking…');
    expect(screen.queryByText('a rule')).not.toBeInTheDocument();
    expect(screen.queryByRole('navigation')).not.toBeInTheDocument();
  });

  it('announces the outcome in the same status region once checking settles', () => {
    const { rerender } = render(
      <FilesetValidationChecks
        status="checking"
        results={[result('a', 'not-checked'), result('b', 'not-checked')]}
      />
    );
    const region = screen.getByRole('status');

    rerender(
      <FilesetValidationChecks
        status="settled"
        results={[result('a', 'failed'), result('b', 'passed')]}
      />
    );

    expect(screen.getByRole('status')).toBe(region);
    expect(region).toHaveTextContent('Checks finished: 1 check passed, 1 check failed.');
  });

  it('lists every rule as not checked yet, collapsed until opened', async () => {
    render(
      <FilesetValidationChecks
        status="idle"
        results={[result('a', 'not-checked'), result('b', 'not-checked')]}
      />
    );

    expect(screen.getByText('2 checks not checked yet')).toBeInTheDocument();
    expect(screen.getByText('a rule')).not.toBeVisible();

    await userEvent.click(screen.getByText('2 checks not checked yet'));

    expect(screen.getByText('a rule')).toBeVisible();
    expect(screen.getByText('b rule')).toBeVisible();
  });

  it('groups results under counts, with every group collapsed on first render', () => {
    render(
      <FilesetValidationChecks
        status="settled"
        results={[
          result('bad', 'failed'),
          result('good1', 'passed'),
          result('good2', 'passed'),
          result('later', 'not-checked'),
        ]}
      />
    );

    expect(screen.getByText('1 check failed')).toBeInTheDocument();
    expect(screen.getByText('2 checks passed')).toBeInTheDocument();
    expect(screen.getByText('1 check not checked yet')).toBeInTheDocument();
    expect(screen.getByText('bad remedy')).not.toBeVisible();
    expect(screen.getByText('good1 rule')).not.toBeVisible();
    expect(screen.getByText('later rule')).not.toBeVisible();
  });

  it('opens the failed group when a check run settles with failures', () => {
    const { rerender } = render(
      <FilesetValidationChecks status="idle" results={[result('bad', 'not-checked')]} />
    );
    rerender(
      <FilesetValidationChecks status="checking" results={[result('bad', 'not-checked')]} />
    );
    rerender(<FilesetValidationChecks status="settled" results={[result('bad', 'failed')]} />);

    expect(screen.getByText('bad remedy')).toBeVisible();
  });

  it('keeps the failed group closed after the user closes it, until the failures change', async () => {
    const { rerender } = render(
      <FilesetValidationChecks status="idle" results={[result('a', 'not-checked')]} />
    );
    rerender(
      <FilesetValidationChecks
        status="settled"
        results={[result('a', 'failed'), result('b', 'passed')]}
      />
    );
    await userEvent.click(screen.getByText('1 check failed'));
    expect(screen.getByText('a remedy')).not.toBeVisible();

    rerender(
      <FilesetValidationChecks
        status="settled"
        results={[result('a', 'failed'), result('b', 'passed')]}
      />
    );
    expect(screen.getByText('a remedy')).not.toBeVisible();

    rerender(
      <FilesetValidationChecks
        status="settled"
        results={[result('a', 'failed'), result('b', 'failed')]}
      />
    );
    expect(screen.getByText('a remedy')).toBeVisible();
    expect(screen.getByText('b remedy')).toBeVisible();
  });

  it('shows the remedy on a failed row and the rule on passed and unchecked rows', async () => {
    render(
      <FilesetValidationChecks
        status="settled"
        results={[
          result('bad', 'failed'),
          result('good', 'passed'),
          result('later', 'not-checked'),
        ]}
      />
    );
    await userEvent.click(screen.getByText('1 check failed'));
    await userEvent.click(screen.getByText('1 check passed'));
    await userEvent.click(screen.getByText('1 check not checked yet'));

    expect(screen.getByText('bad remedy')).toBeVisible();
    expect(screen.queryByText('bad rule')).not.toBeInTheDocument();
    expect(screen.getByText('good rule')).toBeVisible();
    expect(screen.getByText('later rule')).toBeVisible();
  });

  it('counts an unmet optional check as passed and never as failed', () => {
    render(
      <FilesetValidationChecks
        status="settled"
        results={[result('required', 'passed'), result('nice', 'optional-not-met', true)]}
      />
    );

    expect(screen.getByText('2 checks passed')).toBeInTheDocument();
    expect(screen.queryByText(/checks? failed/)).not.toBeInTheDocument();
    expect(screen.getByTestId('fileset-check-nice')).toHaveTextContent(
      'Optional, not met: nice remedy'
    );
  });

  it('titles the list in every state, including while checking', () => {
    const { rerender } = render(
      <FilesetValidationChecks status="checking" results={[result('a', 'not-checked')]} />
    );
    expect(screen.getByText('Validation checks')).toBeInTheDocument();

    rerender(<FilesetValidationChecks status="idle" results={[result('a', 'not-checked')]} />);
    expect(screen.getByText('Validation checks')).toBeInTheDocument();

    rerender(<FilesetValidationChecks status="settled" results={[result('a', 'failed')]} />);
    expect(screen.getByText('Validation checks')).toBeInTheDocument();
  });

  it('orders the groups passed, failed, needs mapping, then not checked yet', () => {
    render(
      <FilesetValidationChecks
        status="settled"
        results={[
          result('later', 'not-checked'),
          result('map', 'needs-mapping'),
          result('bad', 'failed'),
          result('good', 'passed'),
        ]}
      />
    );

    expect(screen.getAllByText(/^\d+ checks? /).map((trigger) => trigger.textContent)).toEqual([
      '1 check passed',
      '1 check failed',
      '1 check needs mapping',
      '1 check not checked yet',
    ]);
  });

  it('uses the filled icon for every row state', () => {
    render(
      <FilesetValidationChecks
        status="settled"
        results={[
          result('bad', 'failed'),
          result('good', 'passed'),
          result('nice', 'optional-not-met', true),
          result('later', 'not-checked'),
        ]}
      />
    );

    const iconOf = (id: string) =>
      screen
        .getByTestId(`fileset-check-${id}`)
        // eslint-disable-next-line testing-library/no-node-access -- the icon has no role or text; its sprite href names the variant
        .querySelector('use')
        ?.getAttribute('href');
    expect(iconOf('bad')).toMatch(/-fill-error$/);
    expect(iconOf('good')).toMatch(/-fill-check-circle$/);
    expect(iconOf('nice')).toMatch(/-fill-info-circle$/);
    expect(iconOf('later')).toMatch(/-fill-subtract-circle$/);
  });

  it('names every state in text, not by colour alone', () => {
    render(
      <FilesetValidationChecks
        status="settled"
        results={[
          result('bad', 'failed'),
          result('good', 'passed'),
          result('nice', 'optional-not-met', true),
          result('later', 'not-checked'),
        ]}
      />
    );

    expect(screen.getByTestId('fileset-check-bad')).toHaveTextContent('Failed:');
    expect(screen.getByTestId('fileset-check-good')).toHaveTextContent('Passed:');
    expect(screen.getByTestId('fileset-check-nice')).toHaveTextContent('Optional, not met:');
    expect(screen.getByTestId('fileset-check-later')).toHaveTextContent('Not checked yet:');
  });

  describe('needs mapping', () => {
    it('groups them apart from failed, singular and plural', () => {
      const { rerender } = render(
        <FilesetValidationChecks
          status="settled"
          results={[result('a', 'needs-mapping'), result('b', 'needs-mapping')]}
        />
      );
      expect(screen.getByText('2 checks need mapping')).toBeInTheDocument();
      expect(screen.queryByText(/checks? failed/)).not.toBeInTheDocument();

      rerender(
        <FilesetValidationChecks
          status="settled"
          results={[result('a', 'needs-mapping'), result('bad', 'failed')]}
        />
      );
      expect(screen.getByText('1 check needs mapping')).toBeInTheDocument();
      expect(screen.getByText('1 check failed')).toBeInTheDocument();
    });

    it('opens next to failed when a run settles, leaving passed closed', () => {
      const { rerender } = render(
        <FilesetValidationChecks status="checking" results={[result('map', 'not-checked')]} />
      );
      rerender(
        <FilesetValidationChecks
          status="settled"
          results={[
            result('bad', 'failed'),
            result('map', 'needs-mapping'),
            result('good', 'passed'),
          ]}
        />
      );

      expect(screen.getByText('bad remedy')).toBeVisible();
      expect(screen.getByText('map rule')).toBeVisible();
      expect(screen.getByText('good rule')).not.toBeVisible();
    });

    it('opens when a run settles with only passed checks alongside it', () => {
      const { rerender } = render(
        <FilesetValidationChecks status="checking" results={[result('map', 'not-checked')]} />
      );
      rerender(
        <FilesetValidationChecks
          status="settled"
          results={[result('map', 'needs-mapping'), result('good', 'passed')]}
        />
      );

      expect(screen.getByText('map rule')).toBeVisible();
      expect(screen.getByText('good rule')).not.toBeVisible();
    });

    it('stays closed after the user closes it, until the checks needing mapping change', async () => {
      const { rerender } = render(
        <FilesetValidationChecks status="checking" results={[result('a', 'not-checked')]} />
      );
      rerender(
        <FilesetValidationChecks status="settled" results={[result('a', 'needs-mapping')]} />
      );
      await userEvent.click(screen.getByText('1 check needs mapping'));
      expect(screen.getByText('a rule')).not.toBeVisible();

      rerender(
        <FilesetValidationChecks
          status="settled"
          results={[result('a', 'needs-mapping'), result('b', 'needs-mapping')]}
        />
      );
      expect(screen.getByText('a rule')).toBeVisible();
      expect(screen.getByText('b rule')).toBeVisible();
    });

    it('shows the rule, names the state in text and uses the filled info icon', () => {
      const { rerender } = render(
        <FilesetValidationChecks status="checking" results={[result('map', 'not-checked')]} />
      );
      // Lists start collapsed; the group opens when the run settles.
      rerender(
        <FilesetValidationChecks status="settled" results={[result('map', 'needs-mapping')]} />
      );

      expect(screen.getByText('map rule')).toBeVisible();
      expect(screen.queryByText('map remedy')).not.toBeInTheDocument();
      const row = screen.getByTestId('fileset-check-map');
      expect(row).toHaveTextContent('Needs mapping:');
      expect(
        row
          // eslint-disable-next-line testing-library/no-node-access -- the icon has no role or text; its sprite href names the variant
          .querySelector('use')
          ?.getAttribute('href')
      ).toMatch(/-fill-info-circle$/);
    });
  });
});
