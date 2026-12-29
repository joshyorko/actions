import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { AnalyticsPage } from '@/core/pages/Analytics';

vi.mock('recharts', async (load) => ({
  ...(await load<typeof import('recharts')>()),
  ResponsiveContainer: () => null,
}));

function Location() {
  return <output data-testid="url">{useLocation().search}</output>;
}

function mount(search: string, missing = '') {
  const calls: string[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      calls.push(path);
      if (missing === 'empty') {
        return Response.json(path.endsWith('/summary')
          ? { total_runs: 0, completed_runs: 0, duration_samples: 0, runs_today: 0 }
          : []);
      }
      if (missing && path.includes(missing))
        return new Response('unavailable detail', { status: 403 });
      if (path.endsWith('/summary'))
        return Response.json({
          total_runs: 4,
          completed_runs: 3,
          success_rate: 66.7,
          avg_duration_ms: 300,
          duration_samples: 2,
          runs_today: 4,
        });
      if (path.includes('/runs-by-day?days='))
        return Response.json([
          {
            date: '2026-08-18',
            total: 4,
            failed: 1,
            passed: 2,
            cancelled: 1,
            not_run: 0,
            running: 0,
            other: 0,
          },
        ]);
      if (path.endsWith('/runs-by-action')) return Response.json([]);
      throw new Error('unexpected query');
    }),
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/analytics' + search]}>
        <AnalyticsPage />
        <Location />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return calls;
}

afterEach(() => vi.unstubAllGlobals());

it('uses themed controls for both daily filters', async () => {
  mount('');
  await screen.findByText('66.7%');
  const filters = screen.getAllByRole('combobox');
  expect(filters).toHaveLength(2);
  for (const filter of filters) {
    expect(filter).toHaveClass('bg-background', 'text-foreground');
  }
});

it('keeps the requested window editable even before the first Run', async () => {
  mount('?days=7&status=failed', 'empty');
  expect(await screen.findByText('No analytics data yet')).toBeInTheDocument();
  expect(screen.getByLabelText('UTC calendar days')).toHaveValue('7');
  expect(screen.getByLabelText('Daily status')).toHaveValue('failed');
  expect(screen.getAllByText(/Last fetched/).length).toBeGreaterThan(0);
});

it('restores a shared UTC window and status, filters the accessible table, and preserves the route', async () => {
  const calls = mount('?days=7&status=failed&view=inspect');
  const window = await screen.findByLabelText('UTC calendar days');
  expect(window).toHaveValue('7');
  expect(calls.some((path) => path.endsWith('days=7'))).toBe(true);
  expect(screen.getByLabelText('Daily status')).toHaveValue('failed');
  fireEvent.click(await screen.findByText('Daily counts table (UTC)'));
  const table = within(screen.getByRole('table'));
  expect(table.getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
    'Date',
    'Failed',
  ]);
  expect(table.getByRole('link', { name: '1' })).toHaveAttribute(
    'href',
    '/runs?day=2026-08-18&status=failed',
  );
  fireEvent.change(window, { target: { value: '1' } });
  await waitFor(() =>
    expect(calls.some((path) => path.endsWith('days=1'))).toBe(true),
  );
  fireEvent.change(screen.getByLabelText('Daily status'), {
    target: { value: 'cancelled' },
  });
  const params = new URLSearchParams(
    screen.getByTestId('url').textContent ?? '',
  );
  expect([...params.entries()]).toEqual([
    ['days', '1'],
    ['status', 'cancelled'],
    ['view', 'inspect'],
  ]);
});

it('keeps the daily series when summary is denied and falls back from unsupported filters', async () => {
  const calls = mount('?days=900&status=invalid', '/summary');
  expect(
    await screen.findByText('Access to summary metrics denied.'),
  ).toBeInTheDocument();
  expect(screen.getByLabelText('UTC calendar days')).toHaveValue('30');
  expect(screen.getByLabelText('Daily status')).toHaveValue('all');
  expect(calls.some((path) => path.endsWith('days=900'))).toBe(false);
  expect(screen.getByText('2026-08-18')).toBeInTheDocument();
  expect(
    screen.queryByText(/unavailable detail|No analytics data yet/),
  ).not.toBeInTheDocument();
});

it('shows a local retry for unavailable daily data and retains all-time results', async () => {
  const calls = mount('', '/runs-by-day');
  expect(
    await screen.findByText('Access to daily counts denied.'),
  ).toBeInTheDocument();
  expect(screen.getByText('66.7%')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Retry daily counts' }));
  await waitFor(() =>
    expect(calls.filter((path) => path.includes('/runs-by-day'))).toHaveLength(
      2,
    ),
  );
  expect(calls.filter((path) => path.endsWith('/summary'))).toHaveLength(1);
});
