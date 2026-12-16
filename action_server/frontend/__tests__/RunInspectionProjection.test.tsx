import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { LogsPage } from '../src/core/pages/Logs';
import { ArtifactsPage } from '../src/core/pages/Artifacts';
import { getRunMetadata, RuntimeApiError } from "../src/shared/runtime-api";

const metadata = { id: 'run-1', numbered_id: 7, status: 2, start_time: '2026-01-01T00:00:00Z' };
const detail = { ...metadata, inputs: 'private input', result: 'private result' };
const mount = (path: string) => render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter initialEntries={[path]}><Routes><Route path="/logs/:runId" element={<LogsPage />} /><Route path="/artifacts/:runId" element={<ArtifactsPage />} /></Routes></MemoryRouter></QueryClientProvider>);

afterEach(() => vi.restoreAllMocks());
describe('Run inspection projection', () => {
  it('requests metadata and console on Logs open; requests full detail only on explicit inspection', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const path = String(input);
      if (path.includes('/fields?')) return Response.json(metadata);
      if (path.endsWith('/console')) return Response.json({ text: '', truncated: false });
      if (path.endsWith('/api/runs/run-1')) return Response.json(detail);
      return new Response('', { status: 404 });
    });
    mount('/logs/run-1');
    expect(await screen.findByText('Run #7')).toBeInTheDocument();
    const paths = () => fetchMock.mock.calls.map(([url]) => String(url));
    expect(paths().some((path) => path.endsWith('/api/runs/run-1'))).toBe(false);
    const projection = paths().find((path) => path.includes('/fields?'))!;
    expect(new URL(projection, 'http://localhost').searchParams.getAll('fields')).toEqual(['id', 'numbered_id', 'status', 'start_time']);
    fireEvent.click(screen.getByText('Show run inputs and result'));
    expect(await screen.findByText('private input')).toBeInTheDocument();
    expect(screen.getByText('private result')).toBeInTheDocument();
    expect(paths().filter((path) => path.endsWith('/api/runs/run-1'))).toHaveLength(1);
  });
  it('never requests full Run details on Artifacts open or refresh', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const path = String(input);
      if (path.includes('/fields?')) return Response.json(metadata);
      if (path.endsWith('/artifacts')) return Response.json([]);
      return new Response('', { status: 404 });
    });
    mount('/artifacts/run-1');
    expect(await screen.findByText('Run #7')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Refresh'));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => String(url).includes('/fields?')).length).toBeGreaterThan(1));
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/api/runs/run-1'))).toBe(false);
  });
  it('reports a failed explicit detail request without presenting empty inputs', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const path = String(input);
      if (path.includes('/fields?')) return Response.json(metadata);
      if (path.endsWith('/console')) return Response.json({ text: '', truncated: false });
      return Response.json({ detail: 'Private upstream denial' }, { status: 403 });
    });
    mount('/logs/run-1');
    fireEvent.click(await screen.findByText('Show run inputs and result'));
    expect(await screen.findByText('Access denied for this Run.')).toBeInTheDocument();
    expect(screen.queryByText(/Private upstream denial/)).not.toBeInTheDocument();
    expect(screen.queryByText('No inputs recorded.')).not.toBeInTheDocument();
  });
});

it("rejects a metadata response for another Run", async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({ ...metadata, id: "other" }));
  await expect(getRunMetadata(metadata.id)).rejects.toBeInstanceOf(RuntimeApiError);
});
