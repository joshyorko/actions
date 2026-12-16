import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { render } from './utils/test-utils';

const state = vi.hoisted(() => ({ executions: {} as Record<string, unknown>, trigger: vi.fn() }));
vi.mock('../src/core/components/schedules/ScheduleForm', () => ({ ScheduleForm: () => null }));
vi.mock('../src/queries/schedules', () => ({
  useSchedules: () => ({ data: [{ id: 'schedule-1', name: 'Daily', action_name: 'Process', schedule_type: 'cron', cron_expression: '0 9 * * *', timezone: 'Europe/Helsinki', enabled: true, created_at: '2026-01-01T00:00:00Z' }] }),
  useScheduleExecutions: () => state.executions,
  useScheduleStats: () => ({ data: undefined }),
  useToggleSchedule: () => ({ mutateAsync: vi.fn() }),
  useTriggerSchedule: () => ({ mutateAsync: state.trigger }),
  useDeleteSchedule: () => ({ mutateAsync: vi.fn() }),
}));
import { SchedulesPage } from '../src/core/pages/Schedules';

afterEach(() => vi.restoreAllMocks());
beforeEach(() => { state.executions = { data: [], isLoading: false, error: null }; state.trigger.mockReset(); });

describe('schedule execution evidence', () => {
  it('distinguishes no recorded execution from a successful one', () => {
    render(<SchedulesPage />);
    expect(screen.getByText('No recorded execution')).toBeInTheDocument();
    expect(screen.getByText(/Europe\/Helsinki/)).toBeInTheDocument();
    expect(screen.getByText('Process')).toBeInTheDocument();
  });

  it('shows the latest recorded failure and links only an actual Run ID', async () => {
    state.executions.data = [{ status: 'failed', actual_start_time: '2026-01-02T09:00:00Z', run_id: 'run-123', error_message: 'Worker unavailable', error_code: 'worker-error' }];
    render(<SchedulesPage />);
    expect(screen.getByText('failed')).toBeInTheDocument();
    expect(screen.getByText('Worker unavailable')).toBeInTheDocument();
    expect(screen.getByText('worker-error')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'View Run logs' })).toHaveAttribute('href', '/logs/run-123');
    await waitFor(() => expect(screen.queryByText('No recorded execution')).not.toBeInTheDocument());
  });


  it('shows a recorded skip reason without inventing failure details', () => {
    state.executions.data = [{ status: 'skipped', actual_start_time: '2026-01-02T09:00:00Z', skip_reason: 'Already running' }];
    render(<SchedulesPage />);
    expect(screen.getByText('Already running')).toBeInTheDocument();
    expect(screen.queryByText('Error:')).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'View Run logs' })).not.toBeInTheDocument();
  });

  it('keeps the filter available when no schedules match', () => {
    render(<SchedulesPage />);
    fireEvent.change(screen.getByRole('combobox', { name: 'Filter schedules by status' }), { target: { value: 'disabled' } });
    expect(screen.queryByText('Daily')).not.toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'Filter schedules by status' })).toHaveValue('disabled');
  });


  it('requires confirmation and reports the server execution status on trigger', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true);
    state.trigger.mockResolvedValue({ id: 'execution-1', status: 'running' });
    render(<SchedulesPage />);
    const openMenu = () => fireEvent.keyDown(screen.getByRole('button', { name: 'More actions' }), { key: 'Enter' });
    openMenu();
    fireEvent.click(await screen.findByText('Trigger Now'));
    expect(state.trigger).not.toHaveBeenCalled();
    openMenu();
    fireEvent.click(await screen.findByText('Trigger Now'));
    await waitFor(() => expect(state.trigger).toHaveBeenCalledWith('schedule-1'));
    expect(await screen.findByText('Trigger acknowledged. Execution status: running.')).toBeInTheDocument();
    expect(confirm).toHaveBeenCalledTimes(2);
  });

  it('does not claim an empty history when the history request failed', () => {
    state.executions = { error: new Error('denied'), isLoading: false };
    render(<SchedulesPage />);
    expect(screen.getByText('Execution history unavailable')).toBeInTheDocument();
    expect(screen.queryByText('No recorded execution')).not.toBeInTheDocument();
  });
});
