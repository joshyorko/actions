import {
    act,
    fireEvent,
    render,
    screen,
    waitFor,
} from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
    console: vi.fn(),
    detail: vi.fn(),
    metadata: vi.fn(),
}));
vi.mock("@/shared/runtime-api", () => ({
    getRuntimeConsole: api.console,
    getRuntimeRun: api.detail,
}));
vi.mock("@/queries/runMetadata", () => ({ useRunMetadata: api.metadata }));
import { LogsPage } from "@/core/pages/Logs";
import { RunStatus } from "@/shared/types";

afterEach(() => {
    vi.useRealTimers();
});

it("follows bounded snapshots, refreshes on cancellation, and resets on selection", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const tick = () =>
        act(async () => {
            await vi.advanceTimersByTimeAsync(5000);
        });
    let status = RunStatus.NOT_RUN;
    let statusError: Error | undefined;
    const refreshMetadata = vi.fn();
    api.metadata.mockImplementation((id: string) => ({
        data: {
            id,
            numbered_id: id === "a" ? 1 : 2,
            start_time: "2026-01-01T00:00:00Z",
            status,
        },
        error: statusError,
        refetch: refreshMetadata,
    }));
    api.console.mockImplementation(async (id: string) => ({
        text: `output ${id}`,
        truncated: false,
    }));
    api.detail.mockResolvedValue({ inputs: "secret a", result: "result a" });
    const client = new QueryClient({
        defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const Select = () => {
        const navigate = useNavigate();
        return <button onClick={() => navigate("/logs/b")}>Select b</button>;
    };
    const view = () => (
        <QueryClientProvider client={client}>
            <MemoryRouter initialEntries={["/logs/a"]}>
                <Select />
                <Routes>
                    <Route path="/logs/:runId" element={<LogsPage />} />
                </Routes>
            </MemoryRouter>
        </QueryClientProvider>
    );
    const page = render(view());

    expect(await screen.findByText("output a")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
        "Following every 5 seconds",
    );
    expect(api.detail).not.toHaveBeenCalled();
    await tick();
    expect(api.console).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole("button", { name: "Pause following" }));
    expect(screen.getByRole("status")).toHaveTextContent("Console snapshot");
    await tick();
    expect(api.console).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole("button", { name: "Resume following" }));
    await waitFor(() => expect(api.console).toHaveBeenCalledTimes(3));
    const beforeTerminal = api.console.mock.calls.length;
    status = RunStatus.CANCELLED;
    page.rerender(view());
    await waitFor(() =>
        expect(api.console.mock.calls.length).toBeGreaterThan(beforeTerminal),
    );
    expect(screen.getByText("Cancelled")).toBeInTheDocument();
    statusError = new Error("offline");
    page.rerender(view());
    expect(
        screen.getByText(
            "Run status could not be refreshed. The last known status is shown.",
        ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry status" }));
    expect(refreshMetadata).toHaveBeenCalled();
    statusError = undefined;
    expect(screen.getByRole("status")).toHaveTextContent("Console snapshot");
    const terminalCalls = api.console.mock.calls.length;
    expect(
        screen.queryByRole("button", { name: "Pause following" }),
    ).not.toBeInTheDocument();
    await tick();
    expect(api.console).toHaveBeenCalledTimes(terminalCalls);
    fireEvent.click(screen.getByText("Show run inputs and result"));
    expect(await screen.findByText("secret a")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Select b"));
    expect(await screen.findByText("output b")).toBeInTheDocument();
    expect(screen.queryByText("secret a")).not.toBeInTheDocument();
    expect(screen.queryByText("output a")).not.toBeInTheDocument();
    expect(api.detail).toHaveBeenCalledTimes(1);
    client.clear();
});
