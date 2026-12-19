import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
    describeNativeMcpCatalog,
    searchNativeMcpCatalog,
} from "../src/shared/runtime-api";
import { NativeCatalogStatus } from "../src/core/pages/NativeCatalogStatus";

vi.mock("../src/shared/runtime-api", () => ({
    RuntimeApiError: class RuntimeApiError extends Error {},
    searchNativeMcpCatalog: vi.fn(),
    describeNativeMcpCatalog: vi.fn(),
}));

const searchMock = vi.mocked(searchNativeMcpCatalog);
const describeMock = vi.mocked(describeNativeMcpCatalog);

describe("NativeCatalogStatus", () => {
    beforeEach(() => {
        vi.clearAllMocks();
        searchMock.mockResolvedValue({
            revision: "catalog-revision-1",
            catalog_truncated: false,
            next_page_token: null,
            stale: false,
            results: [
                {
                    name: "jobs__lookup",
                    package: "jobs",
                    action: "lookup",
                    catalog_callable: false,
                    input_schema_available: true,
                    output_schema_available: true,
                },
            ],
        });
        describeMock.mockResolvedValue({
            missing: [],
            revision: "catalog-revision-1",
            stale: false,
            results: [
                {
                    name: "jobs__lookup",
                    package: "jobs",
                    action: "lookup",
                    catalog_callable: false,
                    input_schema_available: true,
                    output_schema_available: true,
                    input_schema: { type: "object" },
                    output_schema: { type: "object" },
                    schema_truncated: false,
                },
            ],
        });
    });

    it("shows authoritative revision, schema status, and direct-tool-only semantics", async () => {
        render(<NativeCatalogStatus packageName="jobs" actionName="lookup" />);

        await waitFor(() =>
            expect(screen.getByText(/catalog-revision-1/)).toBeInTheDocument(),
        );
        expect(
            screen.getByText("Direct tool only. catalog_call is unavailable."),
        ).toBeInTheDocument();
        expect(screen.getByText("Input schema: available")).toBeInTheDocument();
        expect(
            screen.getByText("Output schema: available"),
        ).toBeInTheDocument();
        expect(describeMock).toHaveBeenCalledWith(
            ["jobs__lookup"],
            "catalog-revision-1",
            expect.any(AbortSignal),
        );
    });
});

it.each([
    { catalog_truncated: true, next_page_token: null },
    { catalog_truncated: false, next_page_token: "next" },
])("does not infer absence from a partial catalog page (%j)", async (page) => {
    searchMock.mockResolvedValueOnce({
        revision: "one",
        stale: false,
        results: [],
        ...page,
    });
    render(<NativeCatalogStatus packageName="jobs" actionName="other" />);
    expect(
        await screen.findByText(/partial.*membership is unknown/i),
    ).toBeInTheDocument();
});

it("refuses entries returned from a different Action", async () => {
    searchMock.mockResolvedValueOnce({
        revision: "one",
        stale: false,
        catalog_truncated: false,
        next_page_token: null,
        results: [
            {
                name: "jobs__lookup",
                package: "jobs",
                action: "lookup",
                catalog_callable: true,
                input_schema_available: true,
                output_schema_available: true,
            },
        ],
    });
    describeMock.mockResolvedValueOnce({
        missing: [],
        revision: "one",
        stale: false,
        results: [
            {
                name: "jobs__lookup",
                package: "another",
                action: "lookup",
                catalog_callable: true,
                input_schema_available: true,
                output_schema_available: true,
                input_schema: {},
                output_schema: {},
                schema_truncated: false,
            },
        ],
    });
    render(<NativeCatalogStatus packageName="jobs" actionName="lookup" />);
    expect(
        await screen.findByText(/catalog changed during inspection/i),
    ).toBeInTheDocument();
    expect(
        screen.queryByText(/available through catalog_call/i),
    ).not.toBeInTheDocument();
});

it("refreshes after an unavailable response without rendering an API error body", async () => {
    searchMock.mockRejectedValueOnce(new Error("synthetic raw message"));
    searchMock.mockResolvedValueOnce({
        revision: "after-retry",
        stale: false,
        catalog_truncated: false,
        next_page_token: null,
        results: [],
    });
    render(<NativeCatalogStatus packageName="jobs" actionName="lookup" />);
    expect(
        await screen.findByText(/catalog response could not be read/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/synthetic raw/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Refresh catalog" }));
    expect(
        await screen.findByText(/no matching ordinary/i),
    ).toBeInTheDocument();
});
