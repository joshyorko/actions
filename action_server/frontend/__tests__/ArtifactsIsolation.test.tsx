import { afterEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';

const mock = vi.hoisted(() => ({ list: vi.fn(), preview: vi.fn(), statusError: false }));
vi.mock('@/queries/runMetadata', () => ({
  useRunMetadata: (id: string) => ({ data: { id, numbered_id: 1, status: 1, start_time: '2026-01-01T00:00:00Z' }, error: mock.statusError ? new Error('offline') : null, refetch: vi.fn() }),
}));
vi.mock('@/shared/runtime-api', () => ({
  RuntimeApiError: class RuntimeApiError extends Error {
    constructor(public readonly status: number, message: string) { super(message); }
  },
  getRuntimeConsole: mock.preview,
}));
vi.mock('@/shared/api-client', () => ({ baseUrl: '', fetchRunArtifactsList: mock.list }));
import { ArtifactsPage } from '@/core/pages/Artifacts';

const pending: Array<{id: string, set: (value: unknown) => void}> = [];
const item = (name: string) => ({ data: [{ name, size_in_bytes: 12 }] });
function mount(initial = '/artifacts/run-a') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const Select = () => { const navigate = useNavigate(); return <button onClick={() => navigate('/artifacts/run-b')}>Select run b</button>; };
  return render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[initial]}><Select /><Routes><Route path="/artifacts/:runId" element={<ArtifactsPage />} /></Routes></MemoryRouter></QueryClientProvider>);
}
afterEach(() => { vi.clearAllMocks(); pending.length = 0; mock.statusError = false; });

it('ignores late responses from a prior Run and an older refresh', async () => {
  mock.list.mockImplementation((id, set) => { set({ isPending: true }); pending.push({ id, set }); });
  mount();
  await waitFor(() => expect(pending).toHaveLength(1));
  fireEvent.click(screen.getByText('Select run b'));
  await waitFor(() => expect(pending).toHaveLength(2));
  pending[1].set(item('b.txt'));
  expect(await screen.findByText('b.txt')).toBeInTheDocument();
  pending[0].set(item('old-a.txt'));
  expect(screen.queryByText('old-a.txt')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
  expect(pending).toHaveLength(4);
  pending[3].set(item('new-b.txt'));
  expect(await screen.findByText('new-b.txt')).toBeInTheDocument();
  pending[2].set(item('stale-b.txt'));
  expect(screen.queryByText('stale-b.txt')).not.toBeInTheDocument();
  expect(screen.getByRole('link', { name: 'Download new-b.txt' })).toHaveAttribute('href', '/api/runs/run-b/artifacts/binary-content?artifact_name=new-b.txt');
});

it('hides removed preview, exposes errors and retries only the bounded console', async () => {
  mock.list.mockImplementation((id, set) => { set({ isPending: true }); pending.push({ id, set }); });
  mock.preview.mockRejectedValueOnce(new Error('Forbidden')).mockResolvedValue({ text: '<script>no</script>', truncated: false });
  mock.statusError = true;
  mount();
  await waitFor(() => expect(pending).toHaveLength(1));
  pending[0].set(item('__action_server_output.txt'));
  expect(await screen.findByText(/status could not be refreshed/i)).toBeInTheDocument();
  fireEvent.click(await screen.findByRole('button', { name: 'Preview console' }));
  expect(await screen.findByText(/Forbidden/)).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Close console preview' })).toHaveAttribute('aria-expanded', 'true');
  fireEvent.click(screen.getByRole('button', { name: 'Retry console preview' }));
  expect(await screen.findByText('<script>no</script>')).toBeInTheDocument();
  expect(document.querySelector('script')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
  pending[1].set(item('other.txt'));
  expect(await screen.findByText('other.txt')).toBeInTheDocument();
  expect(screen.queryByText('<script>no</script>')).not.toBeInTheDocument();
  expect(screen.queryByRole('region', { name: 'Console preview' })).not.toBeInTheDocument();
});

it('encodes Run and filename segments for inventory and download', async () => {
  mock.list.mockImplementation((id, set) => { set({ isPending: true }); pending.push({ id, set }); });
  mount('/artifacts/run%20one');
  await waitFor(() => expect(pending).toHaveLength(1));
  expect(pending[0].id).toBe('run%20one');
  pending[0].set(item('nested/a #?&+.txt'));
  const link = await screen.findByRole('link', { name: 'Download nested/a #?&+.txt' });
  expect(link).toHaveAttribute('href', '/api/runs/run%20one/artifacts/binary-content?artifact_name=nested%2Fa%20%23%3F%26%2B.txt');
  expect(link).toHaveAttribute('download', 'a #?&+.txt');
});

it.each([
  ['401 (Unauthorized)', 'Access to artifacts is not authorized.'],
  ['403 (Forbidden)', 'Access to artifacts is not authorized.'],
  ['404 (Not Found)', 'Artifacts are not available for this Run.'],
  ['503 (Service Unavailable)', 'Artifacts are temporarily unavailable. Check the Runtime connection and retry.'],
])('distinguishes artifact list error state for %s', async (rawError, expectedMessage) => {
  mock.list.mockImplementation((_id, set) => set({ isPending: false, errorMessage: rawError }));
  mount('/artifacts/run-err');
  expect(await screen.findByText(expectedMessage)).toBeInTheDocument();
  expect(screen.queryByText(rawError)).not.toBeInTheDocument();
});
