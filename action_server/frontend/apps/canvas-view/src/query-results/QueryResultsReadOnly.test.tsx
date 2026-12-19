import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import "@testing-library/jest-dom/vitest";
import { QueryResultsView, type QueryResultsAdapter } from "./QueryResultsView";

afterEach(cleanup);

const adapter: QueryResultsAdapter = {
    submitQuery: vi.fn(),
    getArtifactStatus: vi.fn(),
};

it("describes an empty saved result without suggesting a search", () => {
    render(
        <QueryResultsView
            adapter={adapter}
            readOnly
            hostResult={{
                revision: 1,
                result: { rows: [], artifact: null, error: null },
            }}
        />,
    );
    expect(screen.getByRole("status")).toHaveTextContent(
        "This published result contains no records.",
    );
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(adapter.submitQuery).not.toHaveBeenCalled();
});

it("describes an absent saved result without suggesting a search", () => {
    render(<QueryResultsView adapter={adapter} readOnly />);
    expect(screen.getByRole("status")).toHaveTextContent(
        "No published result was provided by the host.",
    );
});
