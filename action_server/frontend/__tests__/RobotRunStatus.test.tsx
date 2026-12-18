import "@testing-library/jest-dom/vitest";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { MemoryRouter } from "react-router-dom";

import {
    getRobotRunProgress,
    RobotRunProgressView,
} from "../src/core/pages/Robots";
import { RunStatus } from "@/shared/types";

describe("Robot Run status", () => {
    it("distinguishes waiting, active, and each terminal Run state", () => {
        expect(getRobotRunProgress(RunStatus.NOT_RUN)).toBe("queued");
        expect(getRobotRunProgress(RunStatus.RUNNING)).toBe("running");
        expect(getRobotRunProgress(RunStatus.PASSED)).toBe("completed");
        expect(getRobotRunProgress(RunStatus.FAILED)).toBe("failed");
        expect(getRobotRunProgress(RunStatus.CANCELLED)).toBe("cancelled");
    });

    it("shows canceled as terminal and links to the authoritative Run detail", () => {
        render(
            <MemoryRouter>
                <RobotRunProgressView status="cancelled" runId="robot-run-7" />
            </MemoryRouter>,
        );

        expect(screen.getByText(/Run cancelled/)).toBeInTheDocument();
        expect(
            screen.getByRole("link", { name: "Open Run details" }),
        ).toHaveAttribute("href", "/logs/robot-run-7");
    });
});

import { afterEach, vi } from "vitest";
import { fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RunTaskDialog } from "../src/core/pages/Robots";

vi.mock("@/queries/workItems", () => ({
    useWorkItemQueues: () => ({ data: [] }),
    useWorkItemStats: () => ({}),
    useWorkItems: () => ({}),
    useCreateWorkItem: () => ({}),
}));

afterEach(() => vi.restoreAllMocks());

function mount() {
    const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
    });
    const dialog = render(
        <QueryClientProvider client={client}>
            <MemoryRouter>
                <RunTaskDialog
                    open
                    robotPath="/fixture"
                    taskName="Test"
                    robotName="Probe"
                    onOpenChange={vi.fn()}
                />
            </MemoryRouter>
        </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Run Task" }));
    return dialog;
}

it("polls only bounded Run status until the operator requests the task result", async () => {
    const requests = vi
        .spyOn(globalThis, "fetch")
        .mockImplementation(async (input) => {
            const path = String(input);
            if (path.endsWith("/api/robots/run"))
                return Response.json({
                    status: "REQUESTED",
                    run_id: "owned-id",
                });
            if (path.includes("/fields?"))
                return Response.json({
                    id: "owned-id",
                    numbered_id: 15,
                    status: RunStatus.PASSED,
                    start_time: "2026-01-01T00:00:00Z",
                });
            return Response.json({
                id: "owned-id",
                status: RunStatus.PASSED,
                result: "large result",
            });
        });
    mount();
    expect(await screen.findByText("Task Completed")).toBeInTheDocument();
    const dispatchInit = requests.mock.calls[0][1] as RequestInit | undefined;
    const dispatchHeaders = dispatchInit?.headers as Record<string, string> | undefined;
    expect(dispatchHeaders?.["X-Actions-Robot-Dispatch-Id"]).toBeTruthy();
    expect(String(requests.mock.calls[1][0])).toContain(
        "/api/runs/owned-id/fields?",
    );
    expect(screen.queryByText("large result")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show task result" }));
    expect(await screen.findByText("large result")).toBeInTheDocument();
    expect(requests).toHaveBeenCalledTimes(3);
});

it("offers Cancel run while active and posts to the cancel endpoint", async () => {
    let cancelled = false;
    const requests = vi
        .spyOn(globalThis, "fetch")
        .mockImplementation(async (input) => {
            const path = String(input);
            if (path.endsWith("/api/robots/run"))
                return Response.json({
                    status: "REQUESTED",
                    run_id: "cancel-me",
                });
            if (path.endsWith("/api/runs/cancel-me/cancel")) {
                cancelled = true;
                return Response.json({ status: "cancelled" });
            }
            if (path.includes("/fields?"))
                return Response.json({
                    id: "cancel-me",
                    numbered_id: 22,
                    status: cancelled ? RunStatus.CANCELLED : RunStatus.RUNNING,
                    start_time: "2026-01-01T00:00:00Z",
                });
            return new Response("", { status: 404 });
        });
    mount();
    const cancelButton = await screen.findByRole("button", {
        name: "Cancel run",
    });
    fireEvent.click(cancelButton);
    expect(await screen.findByText("Run Cancelled")).toBeInTheDocument();
    expect(
        requests.mock.calls.some(([url]) =>
            String(url).endsWith("/api/runs/cancel-me/cancel"),
        ),
    ).toBe(true);
});

it("never launches again when status retrieval fails", async () => {
    const requests = vi
        .spyOn(globalThis, "fetch")
        .mockResolvedValueOnce(
            Response.json({ status: "REQUESTED", run_id: "owned-id" }),
        )
        .mockRejectedValueOnce(new Error("offline"))
        .mockResolvedValue(
            Response.json({
                id: "owned-id",
                numbered_id: 15,
                status: RunStatus.CANCELLED,
                start_time: "2026-01-01T00:00:00Z",
            }),
        );
    mount();
    fireEvent.click(
        await screen.findByRole("button", { name: "Refresh status" }),
    );
    await waitFor(() =>
        expect(screen.getByText("Run Cancelled")).toBeInTheDocument(),
    );
    expect(
        requests.mock.calls.filter(([url]) =>
            String(url).endsWith("/api/robots/run"),
        ),
    ).toHaveLength(1);
});

it("does not offer an immediate replay after a lost submission response", async () => {
    const requests = vi
        .spyOn(globalThis, "fetch")
        .mockRejectedValueOnce(new Error("offline"));
    mount();
    expect(
        await screen.findByRole("link", { name: "Open Run History" }),
    ).toHaveAttribute("href", "/runs");
    expect(requests).toHaveBeenCalledTimes(1);
    expect(
        screen.queryByRole("button", { name: "Run Again" }),
    ).not.toBeInTheDocument();
});

it("stops observing a late submission response after dialog close", async () => {
    let resolve!: (value: Response) => void;
    const requests = vi.spyOn(globalThis, "fetch").mockImplementationOnce(
        () =>
            new Promise<Response>((done) => {
                resolve = done;
            }),
    );
    mount();
    await waitFor(() => expect(requests).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    resolve(Response.json({ status: "REQUESTED", run_id: "late-run" }));
    await waitFor(() =>
        expect(screen.getByRole("button", { name: "Run Task" })).toBeEnabled(),
    );
    expect(requests).toHaveBeenCalledTimes(1);
});
