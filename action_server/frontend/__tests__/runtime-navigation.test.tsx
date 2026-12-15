import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import "@testing-library/jest-dom/vitest";
import { MemoryRouter } from "react-router-dom";
import { RuntimeNavigation } from "../src/app/RuntimeNavigation";

vi.mock("../src/shared/hooks/useTheme", () => ({
    useTheme: () => ({ theme: "light", cycleTheme: vi.fn() }),
}));

beforeEach(() => window.localStorage.clear());

function navigation(path = "/overview") {
    return render(
        <MemoryRouter initialEntries={[path]}>
            <RuntimeNavigation />
        </MemoryRouter>,
    );
}

describe("Runtime navigation", () => {
    it("keeps named, visible icons and the active run destination when collapsed", async () => {
        const user = userEvent.setup();
        navigation("/logs/run-1");
        await user.click(
            screen.getByRole("button", { name: "Collapse sidebar" }),
        );
        const nav = screen.getByRole("navigation", {
            name: "Runtime navigation",
        });
        for (const name of [
            "Overview",
            "Runs",
            "Work Items",
            "Analytics",
            "Actions",
            "Robots",
            "Schedules",
        ]) {
            const link = within(nav).getByRole("link", { name });
            expect(link.querySelector("svg")).toBeInTheDocument();
            expect(link).toHaveAttribute("title", name);
        }
        expect(within(nav).getByRole("link", { name: "Runs" })).toHaveAttribute(
            "aria-current",
            "page",
        );
        expect(
            within(nav)
                .getByRole("button", { name: "OpenAPI spec" })
                .querySelector("svg"),
        ).toBeInTheDocument();
        await user.tab();
        expect(document.activeElement).not.toBe(document.body);
    });

    it("explains the MCP host boundary without presenting a Canvas or Data route", async () => {
        const user = userEvent.setup();
        navigation();
        await user.click(
            screen.getByRole("button", { name: /Canvas and Data access/i }),
        );
        expect(
            screen.getByText(/MCP Apps-compatible host/i),
        ).toBeInTheDocument();
        expect(screen.getByText(/canvas_open/)).toBeInTheDocument();
        expect(screen.getByText(/not a browser URL/i)).toBeInTheDocument();
        expect(
            screen.queryByRole("link", { name: /^Canvas$/i }),
        ).not.toBeInTheDocument();
        expect(
            screen.queryByRole("link", { name: /^Data$/i }),
        ).not.toBeInTheDocument();
    });

    it("restores the collapsed preference and remains usable if storage is blocked", async () => {
        window.localStorage.setItem("sidebar-collapsed", "true");
        const first = navigation();
        expect(
            await screen.findByRole("button", { name: "Expand sidebar" }),
        ).toBeInTheDocument();
        first.unmount();
        vi.spyOn(window.Storage.prototype, "getItem").mockImplementation(() => {
            throw new Error("blocked");
        });
        vi.spyOn(window.Storage.prototype, "setItem").mockImplementation(() => {
            throw new Error("blocked");
        });
        navigation();
        await userEvent
            .setup()
            .click(screen.getByRole("button", { name: "Collapse sidebar" }));
        expect(screen.getByRole("link", { name: "Runs" })).toBeInTheDocument();
        vi.restoreAllMocks();
    });
});
