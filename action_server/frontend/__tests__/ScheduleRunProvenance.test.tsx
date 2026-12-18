import { fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup } from "@testing-library/react";
const api = vi.hoisted(() => ({ detail: vi.fn(), schedule: vi.fn() }));
vi.mock("@/shared/runtime-api", () => ({
    RuntimeApiError: class extends Error {
        constructor(
            public status: number,
            message: string,
        ) {
            super(message);
        }
    },
    cancelRuntimeRun: vi.fn(),
    getRuntimeRun: api.detail,
    getRunScheduleExecution: api.schedule,
    getRuntimeConsole: async () => ({ text: "", truncated: false }),
}));
vi.mock("@/queries/runMetadata", () => ({
    useRunMetadata: () => ({
        data: {
            id: "run-a",
            numbered_id: 1,
            start_time: "2026-01-01",
            status: 2,
        },
    }),
}));
import { RuntimeApiError } from "@/shared/runtime-api";
import { LogsPage } from "@/core/pages/Logs";
afterEach(() => {
    cleanup();
    vi.clearAllMocks();
});
for (const [lineage, expected] of [
    [404, "Schedule provenance is unavailable for this Run or Runtime."],
    [401, "Access to Schedule provenance denied."],
    [403, "Access to Schedule provenance denied."],
    [503, "Schedule lookup failed."],
    [{ state: "none" }, "No linked Schedule execution found."],
    [{ state: "ambiguous" }, "Schedule provenance is ambiguous."],
    [
        { state: "linked", schedule_id: "schedule-1", execution_id: "exec-1" },
        "Schedule execution: exec-1",
    ],
] as const) {
    it(`shows ${expected}`, async () => {
        api.detail.mockResolvedValue({ inputs: "{}", result: "{}" });
        if (typeof lineage === "number")
            api.schedule.mockRejectedValueOnce(
                new RuntimeApiError(lineage, "hidden"),
            );
        else api.schedule.mockResolvedValue(lineage);
        const client = new QueryClient({
            defaultOptions: { queries: { retry: false } },
        });
        render(
            <QueryClientProvider client={client}>
                <MemoryRouter initialEntries={["/logs/run-a"]}>
                    <Routes>
                        <Route path="/logs/:runId" element={<LogsPage />} />
                    </Routes>
                </MemoryRouter>
            </QueryClientProvider>,
        );
        expect(api.detail).not.toHaveBeenCalled();
        expect(api.schedule).not.toHaveBeenCalled();
        fireEvent.click(screen.getByText("Show run inputs and result"));
        expect(await screen.findByText(expected)).toBeInTheDocument();
        expect(api.schedule).toHaveBeenCalledTimes(1);
        if (lineage === 503) {
            api.schedule.mockResolvedValueOnce({ state: "none" });
            fireEvent.click(
                screen.getByRole("button", { name: "Retry Schedule lookup" }),
            );
            expect(
                await screen.findByText("No linked Schedule execution found."),
            ).toBeInTheDocument();
            expect(api.detail).toHaveBeenCalledTimes(1);
        } else {
            expect(
                screen.queryByRole("button", { name: "Retry Schedule lookup" }),
            ).not.toBeInTheDocument();
        }
        if (typeof lineage !== "number" && lineage.state === "linked") {
            expect(
                screen.getByText("Schedule: schedule-1"),
            ).toBeInTheDocument();
            expect(
                screen.getByRole("link", { name: "View schedule" }),
            ).toHaveAttribute("href", "/schedules?search=schedule-1");
        }
        client.clear();
    });
}
