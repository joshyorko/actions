import { fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";

const feed = vi.hoisted(() => ({
  refresh: vi.fn(),
  phase: "connected",
  updated: Date.parse("2026-01-02T16:30:00Z"),
}));

vi.mock("@/shared/context/actionServerContext", () => ({
  useActionServerContext: () => ({
    loadedActions: { data: [] },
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
    },
  }),
}));

import { OverviewPage } from "@/core/pages/Overview";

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
