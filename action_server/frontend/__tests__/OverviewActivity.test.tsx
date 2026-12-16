import { fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";

const feed = vi.hoisted(() => ({
  refresh: vi.fn(),
  phase: "connected",
  updated: Date.parse("2026-01-02T16:30:00Z"),
  packages: {} as {
    isPending?: boolean;
    errorMessage?: string;
    errorStatus?: number;
  },
  runs: {} as {
    isPending?: boolean;
    errorMessage?: string;
    errorStatus?: number;
  },
}));

afterEach(() => {
  feed.packages = {};
  feed.runs = {};
});

vi.mock("@/shared/context/actionServerContext", () => ({
  useActionServerContext: () => ({
    loadedActions: { data: [], ...feed.packages },
    loadedServerConfig: { data: {} },
    loadedRuns: {
      updatedAt: feed.updated,
      refresh: feed.refresh,
      livePhase: feed.phase,
      data: [1, 3, 0, 2, 4, 3].map((status, index) => ({
        id: "run-" + index,
        numbered_id: 6 - index,
        status,
        start_time: "2026-01-02T16:30:00Z",
        run_type: index ? "action" : "robot",
        robot_task_name: index ? undefined : "Reconcile",
      })),
      ...feed.runs,
    },
  }),
}));

import { OverviewPage } from "@/core/pages/Overview";

it.each([
  [{ isPending: true }, "Loading action packages…"],
  [
    { errorMessage: "hidden", errorStatus: 403 },
    "Access to action packages denied.",
  ],
  [
    { errorMessage: "hidden", errorStatus: 503 },
    "Action packages unavailable.",
  ],
] as const)(
  "keeps Run triage available when the catalog is incomplete",
  (state, message) => {
    feed.packages = state;
    render(
      <MemoryRouter>
        <OverviewPage />
      </MemoryRouter>,
    );
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(screen.queryByText("No actions available")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Failed 2" })).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Investigate failed Run #5" }),
    ).toHaveAttribute("href", "/logs/run-1");
    expect(screen.queryByText("hidden")).not.toBeInTheDocument();
  },
);

it("keeps the catalog when Run history is denied and hides prior Run counts", () => {
  feed.runs = { errorMessage: "hidden", errorStatus: 403 };
  render(
    <MemoryRouter>
      <OverviewPage />
    </MemoryRouter>,
  );
  expect(screen.getByText("Access to Run History denied.")).toBeInTheDocument();
  expect(screen.getByText("No actions available")).toBeInTheDocument();
  expect(
    screen.queryByText(/loaded runs|Reconcile|hidden/i),
  ).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Last Run update")).not.toBeInTheDocument();
});

it("links loaded status counts to server filters and limits recent activity", () => {
  render(
    <MemoryRouter>
      <OverviewPage />
    </MemoryRouter>,
  );
  expect(screen.getByText(/6 loaded runs/i)).toBeInTheDocument();
  for (const [name, status] of [
    ["Running 1", "running"],
    ["Failed 2", "failed"],
    ["Not run 1", "not_run"],
  ]) {
    expect(screen.getByRole("link", { name })).toHaveAttribute(
      "href",
      "/runs?status=" + status,
    );
  }
  expect(
    screen.getByRole("link", { name: /Run #6.*Reconcile/i }),
  ).toHaveAttribute("href", "/logs/run-0");
  expect(screen.getAllByRole("listitem")).toHaveLength(5);
  expect(screen.queryByText(/Run #1\b/)).not.toBeInTheDocument();
});

it("identifies offline Run snapshots and offers a keyboard-accessible refresh", () => {
  feed.phase = "offline";
  try {
    render(
      <MemoryRouter>
        <OverviewPage />
      </MemoryRouter>,
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      /live updates are offline/i,
    );
    const clock = screen.getByLabelText("Last Run update");
    expect(clock).toHaveAttribute(
      "datetime",
      new Date(feed.updated).toISOString(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Refresh runs" }));
    expect(feed.refresh).toHaveBeenCalledOnce();
    expect(screen.getByText(/6 loaded runs/)).toBeInTheDocument();
  } finally {
    feed.phase = "connected";
  }
});
