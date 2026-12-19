import { act, cleanup, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, expect, it, vi } from "vitest";
const host = vi.hoisted(() => ({
    listeners: new Map<string, (event: unknown) => void>(),
    callServerTool: vi.fn(),
}));
vi.mock("@modelcontextprotocol/ext-apps/react", () => {
    const app = {
        addEventListener: (name: string, listener: (event: unknown) => void) =>
            host.listeners.set(name, listener),
        getHostContext: () => ({ theme: "dark" }),
        callServerTool: host.callServerTool,
    };
    return {
        useHostStyleVariables: vi.fn(),
        useApp: (options: { onAppCreated: (value: unknown) => void }) => {
            options.onAppCreated(app);
            return { app, isConnected: true, error: null };
        },
    };
});
import { McpCanvasView } from "../McpCanvasView";
afterEach(() => {
    cleanup();
    host.listeners.clear();
    host.callServerTool.mockClear();
});
const page = {
    schemaVersion: "actions.invoice-page/v1",
    rows: [{ id: "invoice", title: "Synthetic", category: "test" }],
    artifact: { handle: "art_AAAAAAAAAAAAAAAAAAAAAA" },
    error: null,
    offset: 0,
    nextOffset: null,
};
it("withholds error-marked invoice metadata and clears earlier page", () => {
    render(<McpCanvasView />);
    const emit = (event: unknown) =>
        act(() => host.listeners.get("toolresult")!(event));
    emit({ isError: false, _meta: { "actions.invoicePage": page } });
    expect(screen.getByText("Synthetic")).toBeInTheDocument();
    emit({ isError: true, _meta: { "actions.invoicePage": page } });
    expect(screen.queryByText("Synthetic")).not.toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
        /unavailable or access denied/i,
    );
    expect(host.callServerTool).not.toHaveBeenCalled();
});
it("clears a previously rendered result when the next host response is denied", () => {
    render(<McpCanvasView />);
    const emit = (event: unknown) =>
        act(() => host.listeners.get("toolresult")!(event));
    emit({ isError: false, _meta: { "actions.invoicePage": page } });
    expect(screen.getByText("Synthetic")).toBeInTheDocument();
    emit({ isError: true });
    expect(screen.queryByText("Synthetic")).not.toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
        /unavailable or access denied/i,
    );
});
