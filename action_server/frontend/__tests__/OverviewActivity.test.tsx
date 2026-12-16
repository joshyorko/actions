import { fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";

const feed = vi.hoisted(() => ({
  refresh: vi.fn(),
  analytics: {
    data: {
      total_runs: 324,
      status_counts: undefined as
        | undefined
        | {
            running: number;
            failed: number;
            not_run: number;
            passed: number;
            cancelled: number;
            other: number;
          },
    },
    error: null as Error | null,
    isPending: false,
    dataUpdatedAt: Date.parse("2026-01-02T16:31:00Z"),
    refetch: vi.fn(),
  },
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
  feed.analytics = {
    data: {
      total_runs: 324,
      status_counts: undefined as
        | undefined
        | {
            running: number;
            failed: number;
            not_run: number;
            passed: number;
            cancelled: number;
            other: number;
          },
    },
    error: null,
    isPending: false,
    dataUpdatedAt: Date.parse("2026-01-02T16:31:00Z"),
    refetch: vi.fn(),
  };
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

vi.mock("@/queries/analytics", () => ({
  useAnalyticsSummary: () => feed.analytics,
}));

import { OverviewPage } from "@/core/pages/Overview";
import { RuntimeApiError } from "@/shared/runtime-api";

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

it("shows the all-time total independently from the loaded status counts", () => {
  render(
    <MemoryRouter>
      <OverviewPage />
    </MemoryRouter>,
  );
  expect(
    screen.getByRole("link", { name: /324.*all-time runs/i }),
  ).toHaveAttribute("href", "/runs");
  expect(screen.getByText(/6 loaded runs/i)).toBeInTheDocument();
  expect(screen.getByText(/excludes pinned runs/i)).toBeInTheDocument();
  expect(screen.getByText(/Pending approvals unavailable/i)).toBeInTheDocument();
  expect(screen.getByLabelText("Total Runs update")).toHaveAttribute(
    "datetime",
    new Date(feed.analytics.dataUpdatedAt).toISOString(),
  );
});

it("keeps loaded counts on analytics failure and retries the total", () => {
  feed.analytics.error = new Error("hidden");
  render(
    <MemoryRouter>
      <OverviewPage />
    </MemoryRouter>,
  );
  expect(screen.getByText("Total Runs unavailable.")).toBeInTheDocument();
  expect(screen.queryByText(/324/)).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Failed 2" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Retry Total Runs" }));
  expect(feed.analytics.refetch).toHaveBeenCalledOnce();
});

it.each([
  [403, "Access to Total Runs denied."],
  [404, "Total Runs unsupported on this Runtime."],
] as const)(
  "distinguishes Analytics access failures (%i)",
  (status, message) => {
    feed.analytics.error = new RuntimeApiError(status, "hidden");
    render(
      <MemoryRouter>
        <OverviewPage />
      </MemoryRouter>,
    );
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(screen.queryByText("hidden")).not.toBeInTheDocument();
  },
);

it("recovers the total after an Analytics failure", () => {
  feed.analytics.error = new Error("hidden");
  const view = render(
    <MemoryRouter>
      <OverviewPage />
    </MemoryRouter>,
  );
  expect(screen.getByText("Total Runs unavailable.")).toBeInTheDocument();
  feed.analytics.error = null;
  view.rerender(
    <MemoryRouter>
      <OverviewPage />
    </MemoryRouter>,
  );
  expect(
    screen.getByRole("link", { name: /324.*all-time runs/i }),
  ).toBeInTheDocument();
  expect(screen.queryByText("Total Runs unavailable.")).not.toBeInTheDocument();
});

it("shows zero for an empty Analytics summary", () => {
  feed.analytics.data.total_runs = 0;
  render(
    <MemoryRouter>
      <OverviewPage />
    </MemoryRouter>,
  );
  expect(
    screen.getByRole("link", { name: /0 all-time runs/i }),
  ).toBeInTheDocument();
});

it("shows loading without inventing a total", () => {
  feed.analytics.isPending = true;
  render(
    <MemoryRouter>
      <OverviewPage />
    </MemoryRouter>,
  );
  expect(screen.getByText("Loading Total Runs…")).toBeInTheDocument();
  expect(screen.queryByText(/324 all-time runs/i)).not.toBeInTheDocument();
});

it("shows all-time status totals separately from loaded history with accurate drilldowns", () => {
  feed.analytics.data.status_counts = {
    running: 8,
    failed: 12,
    not_run: 6,
    passed: 289,
    cancelled: 7,
    other: 2,
  };
  render(
    <MemoryRouter>
      <OverviewPage />
    </MemoryRouter>,
  );
  expect(screen.getByRole("link", { name: "Running 8" })).toHaveAttribute(
    "href",
    "/runs?status=running",
  );
  expect(screen.getByRole("link", { name: "Failed 12" })).toHaveAttribute(
    "href",
    "/runs?status=failed",
  );
  expect(screen.getByRole("link", { name: "Not run 6" })).toHaveAttribute(
    "href",
    "/runs?status=not_run",
  );
  expect(screen.getByRole("link", { name: "Failed 2" })).toBeInTheDocument();
  expect(screen.getByText("Other / unknown 2")).toBeInTheDocument();
});

it("does not invent status totals for older Analytics responses", () => {
  render(
    <MemoryRouter>
      <OverviewPage />
    </MemoryRouter>,
  );
  expect(
    screen.getByText("All-time status counts unsupported on this Runtime."),
  ).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Failed 2" })).toBeInTheDocument();
});

it("does not display incomplete or inconsistent status counts as zeros", () => {
  feed.analytics.data.status_counts = {
    running: 8,
    failed: 12,
    not_run: 6,
    passed: 289,
    cancelled: 7,
    other: 0,
  };
  render(
    <MemoryRouter>
      <OverviewPage />
    </MemoryRouter>,
  );
  expect(
    screen.getByText("All-time status counts unavailable."),
  ).toBeInTheDocument();
  expect(
    screen.queryByRole("link", { name: "Running 8" }),
  ).not.toBeInTheDocument();
});
