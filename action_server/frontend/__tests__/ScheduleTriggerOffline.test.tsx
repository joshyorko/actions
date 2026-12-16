import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { render } from './utils/test-utils';
import { SchedulesPage } from '../src/core/pages/Schedules';

vi.mock('../src/core/components/schedules/ScheduleForm', () => ({ ScheduleForm: () => null }));

const schedule = { id: 'schedule-1', name: 'Daily', schedule_type: 'cron', cron_expression: '0 9 * * *', timezone: 'UTC', enabled: false, created_at: '2026-01-01T00:00:00Z' };
let resolveTrigger: (response: Response) => void;
let rejectTrigger: (error: Error) => void;
let posts: number;
let historyReads: number;

beforeEach(() => {
  posts = 0;
  historyReads = 0;
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  vi.stubGlobal('fetch', vi.fn((url: string, options?: RequestInit) => {
    if (url === '/api/schedules') return Promise.resolve(Response.json({ schedules: [schedule], total: 1 }));
    if (url.startsWith('/api/schedules/schedule-1/executions')) {
      historyReads++;
      return Promise.resolve(Response.json([]));
    }
    if (url === '/api/schedules/schedule-1/trigger' && options?.method === 'POST') {
      posts++;
      return new Promise<Response>((resolve, reject) => { resolveTrigger = resolve; rejectTrigger = reject; });
    }
    throw new Error(`Unexpected request: ${url}`);
  }));
});
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

async function openMenu() {
  fireEvent.keyDown(await screen.findByRole('button', { name: 'More actions' }), { key: 'Enter' });
  return screen.findByRole('menuitem', { name: 'Trigger Now' });
}

describe('manual schedule trigger with offline API fixture', () => {
  it('prevents another submission while pending, then reports the actual failed execution', async () => {
    render(<SchedulesPage />);
    expect(await screen.findByRole('button', { name: 'Enable Daily' })).toBeInTheDocument();
    fireEvent.click(await openMenu());
    await waitFor(() => expect(posts).toBe(1));
    const pending = await openMenu();
    expect(pending).toHaveAttribute('data-disabled');
    fireEvent.click(pending);
    expect(posts).toBe(1);
    resolveTrigger(Response.json({ id: 'execution-1', schedule_id: 'schedule-1', status: 'failed' }));
    expect(await screen.findByText('Trigger acknowledged. Execution status: failed.')).toBeInTheDocument();
  });

  it('does not interpret an HTTP error as proof that execution failed', async () => {
    render(<SchedulesPage />);
    fireEvent.click(await openMenu());
    await waitFor(() => expect(posts).toBe(1));
    const previousReads = historyReads;
    resolveTrigger(new Response('', { status: 500 }));
    expect(await screen.findByText('Trigger response unavailable. The execution may have started. Check history before retrying.')).toBeInTheDocument();
    await waitFor(() => expect(historyReads).toBeGreaterThan(previousReads));
    expect(posts).toBe(1);
  });

  it('reports a lost response as uncertain and refreshes history', async () => {
    render(<SchedulesPage />);
    fireEvent.click(await openMenu());
    await waitFor(() => expect(posts).toBe(1));
    const previousReads = historyReads;
    rejectTrigger(new Error('offline'));
    expect(await screen.findByText('Trigger response unavailable. The execution may have started. Check history before retrying.')).toBeInTheDocument();
    await waitFor(() => expect(historyReads).toBeGreaterThan(previousReads));
    expect(posts).toBe(1);
  });
});
