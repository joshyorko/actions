import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";

const state = vi.hoisted(() => ({ status: 1, preview: vi.fn() }));
vi.mock("@/queries/runMetadata", () => ({
  useRunMetadata: () => ({
    data: {
      id: "run-1",
      numbered_id: 1,
      status: state.status,
      start_time: "2026-01-01T00:00:00Z",
    },
    refetch: vi.fn(),
  }),
}));
vi.mock("@/shared/runtime-api", () => ({
  RuntimeApiError: class RuntimeApiError extends Error {
    constructor(public readonly status: number, message: string) { super(message); }
  },
  getRuntimeConsole: state.preview,
}));
vi.mock("@/shared/api-client", () => ({
  baseUrl: "",
  fetchRunArtifactsList: (_id: string, set: (value: unknown) => void) =>
    set({
      data: [
        { name: "__action_server_output.txt", size_in_bytes: 100 },
        { name: "evil.html", size_in_bytes: 12 },
        { name: "huge.txt", size_in_bytes: 999999999 },
      ],
    }),
}));
import { ArtifactsPage } from "../src/core/pages/Artifacts";
const mount = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <MemoryRouter initialEntries={["/artifacts/run-1"]}>
        <Routes>
          <Route path="/artifacts/:runId" element={<ArtifactsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
afterEach(() => {
  vi.clearAllMocks();
  state.status = 1;
});
describe("bounded artifact preview", () => {
  it("previews only the console explicitly as inert text and labels a running snapshot", async () => {
    state.preview.mockResolvedValue({
      text: "<img src=x onerror=alert(1)>",
      truncated: true,
    });
    mount();
    expect(await screen.findByText(/provisional/i)).toBeInTheDocument();
    expect(state.preview).not.toHaveBeenCalled();
    expect(screen.getAllByRole("button", { name: /preview/i })).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: /preview console/i }));
    expect(
      await screen.findByText("<img src=x onerror=alert(1)>"),
    ).toBeInTheDocument();
    expect(screen.getByText(/earlier output is omitted/i)).toBeInTheDocument();
    expect(document.querySelector("img")).not.toBeInTheDocument();
    expect(state.preview).toHaveBeenCalledWith(
      "run-1",
      expect.any(AbortSignal),
    );
  });
  it("reports denied preview and never presents empty output as success", async () => {
    state.preview.mockRejectedValue(new Error("Forbidden"));
    mount();
    fireEvent.click(
      await screen.findByRole("button", { name: /preview console/i }),
    );
    expect(await screen.findByText(/Forbidden/)).toBeInTheDocument();
    expect(
      screen.queryByText("Console output is empty."),
    ).not.toBeInTheDocument();
  });
  it("labels not-run snapshots provisional and ended Runs as snapshots", async () => {
    state.status = 0;
    const rendered = mount();
    expect(await screen.findByText(/provisional/i)).toBeInTheDocument();
    rendered.unmount();
    state.status = 2;
    mount();
    expect(await screen.findByText(/run ended/i)).toBeInTheDocument();
  });
});
