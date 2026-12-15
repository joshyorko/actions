import { fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { expect, it, vi } from 'vitest';

const history = vi.hoisted(() => ({ pages: vi.fn() }));
vi.mock('@/shared/context/actionServerContext', () => ({ useActionServerContext: () => ({ loadedActions: { data: [] } }) }));
vi.mock('@/queries/runtime', () => ({
  useRuntimeRunPages: history.pages,
  useRuntimeWebsocketStatus: () => ({ data: { phase: 'connected' } }),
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
