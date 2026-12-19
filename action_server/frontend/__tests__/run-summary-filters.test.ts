import { afterEach, expect, it, vi } from 'vitest';
import { listRuntimeRuns } from '@/shared/runtime-api';

afterEach(() => vi.restoreAllMocks());

it('sends history filters to the bounded summary endpoint', async () => {
  const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('[]'));
  await listRuntimeRuns('action', undefined, { limit: 200, offset: 200, search: 'A & B', day: '2026-12-02', status: 'failed', action: 'Invoice', package: 'Accounting' });
  const url = new URL(String(fetchMock.mock.calls[0][0]), 'http://localhost');
  expect(url.pathname).toBe('/api/runs/summary');
  expect(Object.fromEntries(url.searchParams)).toEqual({ limit: '200', offset: '200', run_type: 'action', search: 'A & B', day: '2026-12-02', status: 'failed', action: 'Invoice', package: 'Accounting' });
});
