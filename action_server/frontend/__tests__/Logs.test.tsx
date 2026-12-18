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
    cancel: vi.fn(),
}));
vi.mock("@/shared/runtime-api", () => ({
    RuntimeApiError: class RuntimeApiError extends Error {
        constructor(public readonly status: number, message: string) {
            super(message);
        }
    },
    cancelRuntimeRun: api.cancel,
    getRuntimeConsole: api.console,
    getRuntimeRun: api.detail,
    getRunScheduleExecution: async () => ({ state: "none" }),
}));
vi.mock("@/queries/runMetadata", () => ({ useRunMetadata: api.metadata }));
import { classifyFullLogDocument, LogsPage } from "@/core/pages/Logs";
import { RuntimeApiError } from "@/shared/runtime-api";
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
    expect(screen.getByRole("link", { name: "Artifacts" })).toHaveAttribute("href", "/artifacts/a");
    api.cancel.mockResolvedValueOnce({ status: "cancelled" });
    fireEvent.click(screen.getByRole("button", { name: "Cancel run" }));
    await waitFor(() => expect(api.cancel).toHaveBeenCalledWith("a"));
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

const mountLogs = () => {
    const client = new QueryClient({
        defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    render(
        <QueryClientProvider client={client}>
            <MemoryRouter initialEntries={["/logs/empty"]}>
                <Routes>
                    <Route path="/logs/:runId" element={<LogsPage />} />
                </Routes>
            </MemoryRouter>
        </QueryClientProvider>,
    );
    return client;
};

it("switches log tabs with arrow and Home keyboard controls and retains focus", async () => {
    api.metadata.mockReturnValue({
        data: { id: "empty", numbered_id: 9, start_time: "2026-01-01T00:00:00Z", status: RunStatus.RUNNING },
        refetch: vi.fn(),
    });
    api.console.mockResolvedValue({ text: "known console line", truncated: false });
    api.detail.mockResolvedValue({ inputs: "{}", result: null });
    const client = mountLogs();

    expect(await screen.findByText("known console line")).toBeInTheDocument();
    const consoleTab = screen.getByRole("tab", { name: "Console Output" });
    const fullLogTab = screen.getByRole("tab", { name: "Full Log (HTML)" });
    expect(consoleTab).toHaveAttribute("aria-selected", "true");
    consoleTab.focus();
    fireEvent.keyDown(consoleTab, { key: "ArrowRight" });
    expect(fullLogTab).toHaveFocus();
    expect(fullLogTab).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tabpanel", { name: "Full Log (HTML)" })).toBeInTheDocument();
    fireEvent.keyDown(fullLogTab, { key: "Home" });
    expect(consoleTab).toHaveFocus();
    expect(consoleTab).toHaveAttribute("aria-selected", "true");
    client.clear();
});

it.each([
    [RunStatus.RUNNING, "Run is active; no console output has been captured yet."],
    [RunStatus.PASSED, "Run completed with no console output."],
])("describes empty console honestly for status %s", async (status, message) => {
    api.metadata.mockReturnValue({
        data: { id: "empty", numbered_id: 9, start_time: "2026-01-01T00:00:00Z", status },
        refetch: vi.fn(),
    });
    api.console.mockResolvedValue({ text: "", truncated: false });
    api.detail.mockResolvedValue({ inputs: "{}", result: null });
    const client = mountLogs();
    expect(await screen.findByText(message)).toBeInTheDocument();
    client.clear();
});

it.each([
    [404, "Console output is not available for this Run."],
    [403, "Console output is not authorized."],
])("keeps console API errors safe for HTTP %s", async (status, message) => {
    api.metadata.mockReturnValue({
        data: { id: "empty", numbered_id: 9, start_time: "2026-01-01T00:00:00Z", status: RunStatus.PASSED },
        refetch: vi.fn(),
    });
    api.console.mockRejectedValue(new RuntimeApiError(status, "private provider path"));
    api.detail.mockResolvedValue({ inputs: "{}", result: null });
    const client = mountLogs();
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByText("private provider path")).not.toBeInTheDocument();
    client.clear();
});

it("reports a missing Run without exposing the raw 404 response", async () => {
    api.metadata.mockReturnValue({
        data: undefined,
        error: new RuntimeApiError(404, "Unknown run id: private-id"),
        refetch: vi.fn(),
    });
    const client = mountLogs();
    expect(await screen.findByText("Run not found or no longer available.")).toBeInTheDocument();
    expect(screen.queryByText(/private-id/)).not.toBeInTheDocument();
    client.clear();
});

it("classifies missing, denied, and available same-origin full log documents", () => {
    expect(classifyFullLogDocument("text/plain", "Invalid or missing API Key")).toBe("denied");
    expect(classifyFullLogDocument("application/json", " ".repeat(4097))).toBe("unavailable");
    expect(classifyFullLogDocument("application/json", JSON.stringify({ detail: "log.html not available for requested run." }))).toBe("missing");
    expect(classifyFullLogDocument("application/json", JSON.stringify({ detail: "Not authenticated" }))).toBe("denied");
    expect(classifyFullLogDocument("text/html", "<html><body>log</body></html>")).toBe("available");
    expect(classifyFullLogDocument("application/json", JSON.stringify({ detail: "storage unavailable" }))).toBe("unavailable");
});

it("retains the last console snapshot during a reconnect error", async () => {
    api.metadata.mockReturnValue({
        data: { id: "empty", numbered_id: 9, start_time: "2026-01-01T00:00:00Z", status: RunStatus.RUNNING },
        refetch: vi.fn(),
    });
    api.console
        .mockResolvedValueOnce({ text: "last safe snapshot", truncated: true })
        .mockRejectedValueOnce(new RuntimeApiError(0, "private socket detail"));
    api.detail.mockResolvedValue({ inputs: "{}", result: null });
    const client = mountLogs();
    expect(await screen.findByText("last safe snapshot")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText(/Runtime connection lost/)).toBeInTheDocument();
    expect(screen.getByText("last safe snapshot")).toBeInTheDocument();
    expect(screen.queryByText("private socket detail")).not.toBeInTheDocument();
    expect(screen.getByText(/earlier output is omitted/i)).toBeInTheDocument();
    client.clear();
});

it("renders a safe missing state for the same-origin full-log 404", async () => {
    api.metadata.mockReturnValue({
        data: { id: "empty", numbered_id: 9, start_time: "2026-01-01T00:00:00Z", status: RunStatus.PASSED },
        refetch: vi.fn(),
    });
    api.console.mockResolvedValue({ text: "console line", truncated: false });
    api.detail.mockResolvedValue({ inputs: "{}", result: null });
    const client = mountLogs();
    fireEvent.click(await screen.findByRole("tab", { name: "Full Log (HTML)" }));
    const iframe = await screen.findByTitle("Run Log");
    const document = (iframe as HTMLIFrameElement).contentDocument;
    if (!document) throw new Error("same-origin test frame document missing");
    Object.defineProperty(document, "contentType", { configurable: true, value: "application/json" });
    document.open();
    document.write(`<html><body>${JSON.stringify({ detail: "log.html not available for requested run." })}</body></html>`);
    document.close();
    fireEvent.load(iframe);
    expect(await screen.findByText("Full HTML log is not available for this Run.")).toBeInTheDocument();
    expect(screen.getByRole("alert")).not.toHaveTextContent("log.html not available");
    expect(screen.getByRole("button", { name: "Open in new tab" })).toBeDisabled();
    client.clear();
});
