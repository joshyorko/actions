import { describe, expect, it, vi } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { render } from './utils/test-utils';

vi.mock('../src/shared/runtime-api', async (importOriginal) => ({
  ...await importOriginal<typeof import('../src/shared/runtime-api')>(),
  searchNativeMcpCatalog: async () => ({
    revision: "catalog-empty", results: [], next_page_token: null,
    stale: false, catalog_truncated: false,
  }),
}));

const state = vi.hoisted(() => ({
  robotPath: '/robot-a',
  runsError: '',
  runs: [] as Array<Record<string, unknown>>,
  workItemQueuesSpy: vi.fn(() => ({})),
}));
vi.mock('../src/shared/context/actionServerContext', () => ({
  useActionServerContext: () => ({
    loadedActions: { data: [{ id: 'p', name: 'Package', version: '2.3.4', actions: [
      { id: 'a', name: 'Enabled', enabled: true, file: 'a.py', lineno: 1, docs: '', input_schema: '{}', output_schema: '{}' },
      { id: 'b', name: 'Disabled', enabled: false, file: 'b.py', lineno: 2, docs: '', input_schema: 'invalid', output_schema: '{}' },
    ] }] },
    loadedRuns: state.runsError ? { errorMessage: state.runsError } : { data: state.runs },
    loadedServerConfig: {},
  }),
}));
vi.mock('../src/queries/robots', () => ({ useRobotCatalog: () => ({ data: { robots: [{ name: 'Robot A', path: state.robotPath, environment_hash: 'hash-a', tasks: [{ name: 'Task A', docs: 'Task docs' }] }] } }) }));
vi.mock('../src/queries/workItems', () => ({ useWorkItems: () => ({}), useWorkItemStats: () => ({}), useWorkItemQueues: state.workItemQueuesSpy, useCreateWorkItem: () => ({}) }));
vi.mock('../src/queries/actions', () => ({ useActionRunMutation: () => ({ mutateAsync: vi.fn() }) }));
import { ActionsPage } from '../src/core/pages/Actions';
import { RobotsPage } from '../src/core/pages/Robots';

describe('catalog inspection', () => {
  it('finds disabled actions and does not offer to run them', async () => {
    state.workItemQueuesSpy.mockClear();
    render(<ActionsPage />);
    expect(screen.getAllByText('Package v2.3.4').length).toBeGreaterThan(0);
    expect(state.workItemQueuesSpy).toHaveBeenCalledWith(false);
    fireEvent.change(screen.getByRole('textbox', { name: 'Search actions' }), { target: { value: 'Disabled' } });
    fireEvent.click(screen.getByRole('button', { name: 'Disabled' }));
    expect(screen.getByText('Disabled', { selector: 'h2' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run action' })).toBeDisabled();
    expect(screen.getByText('Invalid input schema')).toBeInTheDocument();
    expect(await screen.findByText(/No matching ordinary MCP tool/)).toBeInTheDocument();
  });
  it('shows robot identity and does not invent a successful run', () => {
    render(<RobotsPage />);
    expect(screen.getByText('/robot-a')).toBeInTheDocument();
    expect(screen.getByText('hash-a')).toBeInTheDocument();
    expect(screen.getByText('No matching Run in loaded history')).toBeInTheDocument();
    fireEvent.change(screen.getByRole('textbox', { name: 'Search robots' }), { target: { value: 'missing' } });
    expect(screen.queryByText('/robot-a')).not.toBeInTheDocument();
  });
  it.each(["/".padEnd(255, "z") + "…", "/".padEnd(259, "z")])(
    'does not claim a shortened Robot path identifies a Run',
    (path) => {
      state.robotPath = path;
      state.runs = [{id: "ambiguous", numbered_id: 8, run_type: "robot", robot_package_path: "/".padEnd(255, "z") + "…", status: 2, start_time: "2026-01-01"}];
      try {
        render(<RobotsPage />);
        expect(screen.getByText(/Run linkage is unconfirmed/)).toBeInTheDocument();
        expect(screen.queryByRole("link", {name: "#8"})).not.toBeInTheDocument();
        expect(screen.queryByText("No matching Run in loaded history")).not.toBeInTheDocument();
      } finally {
        state.robotPath = '/robot-a';
        state.runs = [];
      }
    },
  );
  it('links the latest matching Robot Run and excludes other packages', () => {
    state.runs = [
      { id: 'other', numbered_id: 9, run_type: 'robot', robot_package_path: '/other', status: 2, start_time: '2026-01-03' },
      { id: 'failed', numbered_id: 7, run_type: 'robot', robot_package_path: '/robot-a', robot_task_name: 'Task A', status: 3, start_time: '2026-01-02' },
      { id: 'older', numbered_id: 6, run_type: 'robot', robot_package_path: '/robot-a', status: 2, start_time: '2026-01-01' },
    ];
    render(<RobotsPage />);
    expect(screen.getByRole('link', { name: '#7' })).toHaveAttribute('href', '/logs/failed');
    expect(screen.getByText(/Failed \(Task A\)/)).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: '#9' })).not.toBeInTheDocument();
    state.runs = [];
  });
  it('reports unavailable history rather than an empty history', () => {
    state.runsError = 'denied';
    render(<RobotsPage />);
    expect(screen.getByText('Run history unavailable: denied')).toBeInTheDocument();
    expect(screen.queryByText('No matching Run in loaded history')).not.toBeInTheDocument();
    state.runsError = '';
  });
  it('does not report an empty Action history on error', async () => {
    state.runsError = 'denied';
    render(<ActionsPage />);
    expect(screen.getByText('Run history unavailable: denied')).toBeInTheDocument();
    expect(screen.queryByText('No matching runs in loaded history.')).not.toBeInTheDocument();
    expect(await screen.findByText(/No matching ordinary MCP tool/)).toBeInTheDocument();
    state.runsError = '';
  });
});
