import { fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { expect, it, vi } from 'vitest';

const history = vi.hoisted(() => ({ pages: vi.fn(), cancel: vi.fn() }));
vi.mock('@/shared/context/actionServerContext', () => ({ useActionServerContext: () => ({ loadedActions: { data: [] } }) }));
vi.mock('@/queries/runtime', () => ({
  useRuntimeRunPages: history.pages,
  useRuntimeWebsocketStatus: () => ({ data: { phase: 'connected' } }),
  useCancelRuntimeRun: () => ({ mutate: history.cancel, isPending: false }),
}));
import { RunHistoryPage } from '@/core/pages/RunHistory';

it('keeps filters editable during requests and passes URL drilldowns to history', () => {
  history.pages.mockReturnValue({ isPending: true, data: undefined });
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={['/runs?day=2026-12-02&status=failed&action=Invoice&package=Accounting']}><RunHistoryPage /></MemoryRouter></QueryClientProvider>);
  expect(history.pages).toHaveBeenLastCalledWith('all', { search: '', day: '2026-12-02', status: 'failed', action: 'Invoice', package: 'Accounting' });
  screen.getByPlaceholderText('Filter by name or run id').focus();
  fireEvent.change(screen.getByPlaceholderText('Filter by name or run id'), { target: { value: 'old' } });
  expect(history.pages).toHaveBeenLastCalledWith('all', { search: 'old', day: '2026-12-02', status: 'failed', action: 'Invoice', package: 'Accounting' });
  expect(screen.getByPlaceholderText('Filter by name or run id')).toHaveFocus();
});

it('distinguishes a zero duration from missing Robot timing', () => {
  const robot = {
    run_type: 'robot', robot_task_name: 'Synthetic task',
    start_time: '2026-01-01T00:00:00Z', status: 4,
  };
  history.pages.mockReturnValue({
    isPending: false,
    data: { pages: [[
      { ...robot, id: 'timed', numbered_id: 101, run_time: 0 },
      { ...robot, id: 'untimed', numbered_id: 100, run_time: null },
    ]] },
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/runs']}>
        <RunHistoryPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(screen.getByText('0 ms')).toBeInTheDocument();
  const missing = screen.getByRole('button', {name: 'More actions for run 100'}).closest('tr');
  expect(missing).toHaveTextContent('—');
  expect(missing).not.toHaveTextContent('0 ms');
});

it('offers run cancellation for active runs and direct SPA links to artifacts', () => {
  history.cancel.mockReset();
  history.pages.mockReturnValue({
    isPending: false,
    data: { pages: [[
      { id: 'run-active', numbered_id: 201, action_id: 'a1', run_type: 'action', start_time: '2026-01-01T00:00:00Z', status: 1, run_time: null },
      { id: 'run-done', numbered_id: 200, action_id: 'a1', run_type: 'action', start_time: '2026-01-01T00:00:00Z', status: 2, run_time: 0.25 },
    ]] },
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/runs']}>
        <RunHistoryPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(screen.getByRole('link', { name: 'Artifacts for run 201' })).toHaveAttribute('href', '/artifacts/run-active');
  expect(screen.getByRole('link', { name: 'Artifacts for run 200' })).toHaveAttribute('href', '/artifacts/run-done');
  fireEvent.click(screen.getByRole('button', { name: 'Cancel run 201' }));
  expect(history.cancel).toHaveBeenCalledWith({ runId: 'run-active' }, expect.any(Object));
  expect(screen.queryByRole('button', { name: 'Cancel run 200' })).not.toBeInTheDocument();
});
