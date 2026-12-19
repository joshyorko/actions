import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, expect, it, vi } from "vitest";
import { parseInvoiceToolResult } from "./invoice-bridge";
import { QueryResultsView } from "./QueryResultsView";

afterEach(cleanup);
const page = {
    schemaVersion: "actions.invoice-page/v1",
    rows: [{ id: "invoice", title: "Synthetic", category: "test" }],
    artifact: { handle: "art_AAAAAAAAAAAAAAAAAAAAAA" },
    error: null,
    offset: 0,
    nextOffset: null,
};
const adapter = { submitQuery: vi.fn(), getArtifactStatus: vi.fn() };
it("shows only provenance actually present in the authorized page", () => {
    const result = parseInvoiceToolResult({
        isError: false,
        _meta: { "actions.invoicePage": page },
    });
    render(
        <QueryResultsView
            adapter={adapter}
            readOnly
            hostResult={{ revision: 1, ...result }}
        />,
    );
    expect(screen.getByText("art_AAAAAAAAAAAAAAAAAAAAAA")).toBeInTheDocument();
    expect(
        screen.getByText(
            /source, query identity and run linkage are not provided/i,
        ),
    ).toBeInTheDocument();
    expect(screen.getByText(/scope.*not provided/i)).toBeInTheDocument();
    expect(screen.getByText("Synthetic")).toBeInTheDocument();
    expect(adapter.submitQuery).not.toHaveBeenCalled();
});
it("ignores rows in error-marked protocol result and shows denied or unavailable", () => {
    const result = parseInvoiceToolResult({
        isError: true,
        _meta: { "actions.invoicePage": page },
    });
    render(
        <QueryResultsView
            adapter={adapter}
            readOnly
            hostResult={{ revision: 1, ...result }}
        />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
        /unavailable or access denied/i,
    );
    expect(screen.queryByText("Synthetic")).not.toBeInTheDocument();
});
it("does not display stale rows after an error without metadata", () => {
    const first = parseInvoiceToolResult({
        isError: false,
        _meta: { "actions.invoicePage": page },
    });
    const view = render(
        <QueryResultsView
            adapter={adapter}
            readOnly
            hostResult={{ revision: 1, ...first }}
        />,
    );
    expect(screen.getByText("Synthetic")).toBeInTheDocument();
    const denied = parseInvoiceToolResult({ isError: true });
    view.rerender(
        <QueryResultsView
            adapter={adapter}
            readOnly
            hostResult={{ revision: 2, ...denied }}
        />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
        /unavailable or access denied/i,
    );
    expect(screen.queryByText("Synthetic")).not.toBeInTheDocument();
});

it("withholds prior page after paging denial", async () => {
    const first = parseInvoiceToolResult({
        isError: false,
        _meta: { "actions.invoicePage": { ...page, nextOffset: 1 } },
    });
    const pagingAdapter = {
        ...adapter,
        pageResult: vi.fn().mockRejectedValue(new Error("private denial")),
    };
    render(
        <QueryResultsView
            adapter={pagingAdapter}
            readOnly
            hostResult={{ revision: 1, ...first }}
        />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
        /unavailable or access denied/i,
    );
    expect(screen.queryByText("Synthetic")).not.toBeInTheDocument();
    expect(screen.queryByText(/private denial/)).not.toBeInTheDocument();
});

it("clears cached rows after an artifact authorization failure", async () => {
    const first = parseInvoiceToolResult({
        isError: false,
        _meta: { "actions.invoicePage": page },
    });
    const failedAdapter = {
        ...adapter,
        getArtifactStatus: vi
            .fn()
            .mockRejectedValue(new Error("private denial")),
    };
    render(
        <QueryResultsView
            adapter={failedAdapter}
            readOnly
            hostResult={{ revision: 1, ...first }}
        />,
    );
    fireEvent.click(
        screen.getByRole("button", { name: "Check artifact status" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
        /unavailable or access denied/i,
    );
    expect(screen.queryByText("Synthetic")).not.toBeInTheDocument();
    expect(screen.queryByText(/private denial/)).not.toBeInTheDocument();
});
