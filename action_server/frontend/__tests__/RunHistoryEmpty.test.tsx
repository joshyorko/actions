import { fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { expect, it, vi } from 'vitest';

vi.mock('@/shared/context/actionServerContext', () => ({ useActionServerContext: () => ({ loadedActions: { data: [] } }) }));
vi.mock('@/queries/runtime', () => ({
  useRuntimeRunPages: () => ({ isPending: false, data: { pages: [[]] } }),
  useRuntimeWebsocketStatus: () => ({ data: { phase: 'offline', maxAttempts: 5 } }),
  useCancelRuntimeRun: () => ({ mutate: vi.fn(), isPending: false }),
}));
import { RunHistoryPage } from '@/core/pages/RunHistory';

it('retains offline status, filtering and refresh when unfiltered history is empty', () => {
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, 'invalidateQueries');
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/runs']}><RunHistoryPage /></MemoryRouter></QueryClientProvider>);
  expect(screen.getByText(/Live run updates are offline/)).toBeInTheDocument();
  expect(screen.getByText('No runs recorded yet')).toBeInTheDocument();
  expect(screen.getByPlaceholderText('Filter by name or run id')).toBeInTheDocument();
  fireEvent.click(screen.getByTitle('Refresh runs'));
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['runtime', 'runs'] });
});

it('distinguishes filtered empty results and retains filter controls', () => {
  const client = new QueryClient();
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/runs?status=failed']}><RunHistoryPage /></MemoryRouter></QueryClientProvider>);
  expect(screen.getByText('No runs match these filters.')).toBeInTheDocument();
  expect(screen.getByLabelText('Status')).toHaveValue('failed');
  expect(screen.getByText(/Live run updates are offline/)).toBeInTheDocument();
  expect(screen.getByTitle('Refresh runs')).toBeEnabled();
});
