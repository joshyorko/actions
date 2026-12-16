import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import fixture from "./fixtures/managed-ui.json";
import { ManagedWorkItems } from "../src/core/components/workItems/ManagedWorkItems";

afterEach(() => vi.restoreAllMocks());
const client = () => ({
  capabilities: vi.fn().mockResolvedValue(fixture.capabilities),
  operation: vi.fn().mockImplementation(
    async (command: { operation: string }) =>
      (
        ({
          "queues.list": fixture.queues,
          "items.list": fixture.items,
          "items.get": fixture.item,
        }) as Record<string, unknown>
      )[command.operation],
  ),
});
describe("managed work item operator contract", () => {
  it("discovers and inspects only granted managed data from real handler fixtures", async () => {
    const managed = client();
    render(
      <ManagedWorkItems
        workspaceId={fixture.workspace}
        sessionKey="fixture"
        client={managed}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /Invoice review/ }),
    );
    const id = fixture.item.result.item.id;
    fireEvent.click(
      await screen.findByRole("button", { name: new RegExp(id) }),
    );
    expect(
      await screen.findByText(/business state: ready/i),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Work Item references")).toHaveTextContent(
      `Review ID: ${fixture.item.result.item.review_id}`,
    );
    expect(managed.operation.mock.calls.map(([c]) => c.operation)).toEqual([
      "queues.list",
      "items.list",
      "items.get",
    ]);
    expect(screen.queryByText(/result_digest/)).not.toBeInTheDocument();
  });
  it("fails closed on denied capability, without any operation or fallback", async () => {
    const managed = client();
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    managed.capabilities.mockResolvedValue(fixture.denied as never);
    render(
      <ManagedWorkItems
        workspaceId={fixture.workspace}
        sessionKey="fixture"
        client={managed}
      />,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /unavailable or not authorized/i,
    );
    expect(managed.operation).not.toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalled();
  });
  it("rejects a queue outside the granted workspace", async () => {
    const managed = client();
    const foreign = structuredClone(fixture.queues);
    foreign.result.queues[0].queue.workspace_id = "foreign";
    managed.operation.mockResolvedValue(foreign);
    render(
      <ManagedWorkItems
        workspaceId={fixture.workspace}
        sessionKey="fixture"
        client={managed}
      />,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /unavailable or not authorized/i,
    );
    expect(
      screen.queryByRole("button", { name: /Invoice review/ }),
    ).not.toBeInTheDocument();
  });
  it("fails closed when an inspected workflow reference is malformed", async () => {
    const managed = client();
    const malformed = structuredClone(fixture.item);
    malformed.result.item.review_id = "not-a-uuid";
    managed.operation.mockImplementation(
      async (command: { operation: string }) =>
        command.operation === "items.get"
          ? malformed
          : (
              {
                "queues.list": fixture.queues,
                "items.list": fixture.items,
              } as Record<string, unknown>
            )[command.operation],
    );
    render(
      <ManagedWorkItems
        workspaceId={fixture.workspace}
        sessionKey="malformed-reference"
        client={managed}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /Invoice review/ }),
    );
    const id = fixture.item.result.item.id;
    fireEvent.click(
      await screen.findByRole("button", { name: new RegExp(id) }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /unavailable or not authorized/i,
    );
    expect(
      screen.queryByLabelText("Work Item references"),
    ).not.toBeInTheDocument();
  });
  it("clears an authorized queue when later inspection is denied", async () => {
    const managed = client();
    managed.operation.mockImplementation(
      async (command: { operation: string }) => {
        if (command.operation === "queues.list") return fixture.queues;
        throw new Error("forbidden");
      },
    );
    render(
      <ManagedWorkItems
        workspaceId={fixture.workspace}
        sessionKey="fixture"
        client={managed}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /Invoice review/ }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /unavailable or not authorized/i,
    );
    await waitFor(() =>
      expect(screen.queryByText("Invoice review")).not.toBeInTheDocument(),
    );
  });
});

describe("observing a managed claim", () => {
  const inspect = async (foreign = false) => {
    const managed = client();
    const item = fixture.item.result.item;
    const active = {
      ...item,
      queue_state: "IN_PROGRESS",
      delivery_count: 1,
      lease_deadline_ms: "1767225600000",
      claim: {
        queue: item.queue,
        owner_id: "e31368c3-fcfc-44a4-8418-39c1e83f4407",
        item_id: foreign ? "00000000-0000-0000-0000-000000000000" : item.id,
        epoch: 1,
      },
    };
    managed.operation
      .mockResolvedValueOnce(fixture.queues)
      .mockResolvedValueOnce(fixture.items)
      .mockResolvedValueOnce({
        ...fixture.item,
        result: { ...fixture.item.result, item: active },
      });
    render(
      <ManagedWorkItems
        workspaceId={fixture.workspace}
        sessionKey="reader"
        client={managed}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /Invoice review/ }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: new RegExp(item.id) }),
    );
    return managed;
  };

  it("shows the claim epoch and recorded deadline without asserting ownership", async () => {
    const managed = await inspect();
    expect(await screen.findByText(/Claim epoch 1/)).toHaveTextContent(
      "2026-01-01T00:00:00.000Z",
    );
    expect(screen.queryByText(/e31368c3/)).not.toBeInTheDocument();
    expect(managed.operation.mock.calls.map(([c]) => c.operation)).toEqual([
      "queues.list",
      "items.list",
      "items.get",
    ]);
  });
  it("discards a mismatched claim before rendering references", async () => {
    await inspect(true);
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(
      screen.queryByLabelText("Work Item references"),
    ).not.toBeInTheDocument();
  });
});

describe("managed queue totals and linked Runs", () => {
  it("shows backend counts and preserves independent page truncation", async () => {
    const managed = client();
    const queues = structuredClone(fixture.queues);
    queues.result.next_cursor = "more-queues" as never;
    const items = structuredClone(fixture.items);
    items.result.next_cursor = "more-items" as never;
    managed.operation.mockImplementation(async (c: { operation: string }) =>
      c.operation === "queues.list" ? queues : items,
    );
    render(
      <ManagedWorkItems
        workspaceId={fixture.workspace}
        sessionKey="counts"
        client={managed}
      />,
    );
    expect(
      await screen.findByText(
        /PENDING: 1.*IN_PROGRESS: 0.*COMPLETED: 0.*FAILED: 0/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/Queue counts as of/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Invoice review/ }));
    expect(await screen.findByText(/More items exist/)).toBeInTheDocument();
    expect(screen.getByText(/More queues exist/)).toBeInTheDocument();
  });
  it("honestly displays an empty granted workspace", async () => {
    const managed = client();
    const queues = structuredClone(fixture.queues);
    queues.result.queues = [];
    managed.operation.mockResolvedValue(queues);
    render(
      <ManagedWorkItems
        workspaceId={fixture.workspace}
        sessionKey="empty"
        client={managed}
      />,
    );
    expect(
      await screen.findByText("No managed queues visible."),
    ).toBeInTheDocument();
  });
  it.each([-1, 1.5, Number.MAX_SAFE_INTEGER + 1])(
    "rejects invalid count %s",
    async (bad) => {
      const managed = client();
      const queues = structuredClone(fixture.queues);
      queues.result.queues[0].counts.PENDING = bad;
      managed.operation.mockResolvedValue(queues);
      render(
        <ManagedWorkItems
          workspaceId={fixture.workspace}
          sessionKey="bad"
          client={managed}
        />,
      );
      expect(await screen.findByRole("alert")).toBeInTheDocument();
      expect(screen.queryByText(/Queue state counts/)).not.toBeInTheDocument();
    },
  );
  it.each([false, true])(
    "inspects only the exact linked Run and rejects mismatch=%s",
    async (mismatch) => {
      const managed = client();
      const linked = "1430bd05-eacf-41b5-ab65-a85d0a2787e7";
      const item = structuredClone(fixture.item);
      item.result.item.run_ids = [linked] as never;
      managed.operation.mockImplementation(async (c: { operation: string }) => {
        if (c.operation === "queues.list") return fixture.queues;
        if (c.operation === "items.list") return fixture.items;
        if (c.operation === "items.get") return item;
        if (c.operation === "runs.get")
          return {
            schema_version: fixture.capabilities.schema_version,
            operation: "runs.get",
            result: {
              run: {
                id: mismatch ? fixture.workspace : linked,
                state: "succeeded",
                snapshot: { deployment: item.result.item.queue.deployment },
                attempts: [
                  { id: fixture.workspace, epoch: 2, state: "succeeded" },
                ],
              },
            },
          };
        throw new Error("unexpected operation");
      });
      render(
        <ManagedWorkItems
          workspaceId={fixture.workspace}
          sessionKey="run"
          client={managed}
        />,
      );
      fireEvent.click(
        await screen.findByRole("button", { name: /Invoice review/ }),
      );
      fireEvent.click(
        await screen.findByRole("button", {
          name: new RegExp(item.result.item.id),
        }),
      );
      fireEvent.click(
        await screen.findByRole("button", { name: `Inspect Run ${linked}` }),
      );
      if (mismatch)
        expect(await screen.findByRole("alert")).toBeInTheDocument();
      else
        expect(await screen.findByLabelText("Run metadata")).toHaveTextContent(
          "epoch 2 · succeeded",
        );
      expect(managed.operation.mock.calls.at(-1)?.[0]).toEqual({
        operation: "runs.get",
        queue: item.result.item.queue,
        run_id: linked,
      });
    },
  );
  it("does not inspect Runs when not advertised", async () => {
    const managed = client();
    const caps = structuredClone(fixture.capabilities);
    caps.operations = caps.operations.filter((x) => x !== "runs.get");
    managed.capabilities.mockResolvedValue(caps);
    const item = structuredClone(fixture.item);
    item.result.item.run_ids = [fixture.workspace] as never;
    managed.operation.mockImplementation(
      async (c: { operation: string }) =>
        (
          ({
            "queues.list": fixture.queues,
            "items.list": fixture.items,
            "items.get": item,
          }) as Record<string, unknown>
        )[c.operation],
    );
    render(
      <ManagedWorkItems
        workspaceId={fixture.workspace}
        sessionKey="no-run"
        client={managed}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /Invoice review/ }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: new RegExp(item.result.item.id),
      }),
    );
    expect(
      await screen.findByRole("button", { name: /Inspect Run/ }),
    ).toBeDisabled();
    expect(
      managed.operation.mock.calls.some(([c]) => c.operation === "runs.get"),
    ).toBe(false);
  });
});

describe("managed visible boundaries", () => {
  it("shows zero counts and empty item page without claiming more", async () => {
    const managed = client();
    const queues = structuredClone(fixture.queues);
    queues.result.queues[0].counts = {
      PENDING: 0,
      IN_PROGRESS: 0,
      COMPLETED: 0,
      FAILED: 0,
    };
    const empty = structuredClone(fixture.items);
    empty.result.items = [];
    managed.operation.mockImplementation(async (c: { operation: string }) =>
      c.operation === "queues.list" ? queues : empty,
    );
    render(
      <ManagedWorkItems
        workspaceId={fixture.workspace}
        sessionKey="empty-queue"
        client={managed}
      />,
    );
    expect(
      await screen.findByText(
        /PENDING: 0.*IN_PROGRESS: 0.*COMPLETED: 0.*FAILED: 0/,
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Invoice review/ }));
    expect(
      await screen.findByText("No items visible in this queue."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/More items exist/)).not.toBeInTheDocument();
  });
  it("clears visible counts on a denied linked Run", async () => {
    const managed = client();
    const item = structuredClone(fixture.item);
    item.result.item.run_ids = [fixture.workspace] as never;
    managed.operation.mockImplementation(async (c: { operation: string }) => {
      if (c.operation === "runs.get") throw new Error("forbidden");
      return (
        {
          "queues.list": fixture.queues,
          "items.list": fixture.items,
          "items.get": item,
        } as Record<string, unknown>
      )[c.operation];
    });
    render(
      <ManagedWorkItems
        workspaceId={fixture.workspace}
        sessionKey="revoked"
        client={managed}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /Invoice review/ }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: new RegExp(item.result.item.id),
      }),
    );
    fireEvent.click(await screen.findByRole("button", { name: /Inspect Run/ }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByText(/Queue state counts/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Run metadata")).not.toBeInTheDocument();
  });
});

it("handles a generic empty queue with no state keys", async () => {
  const managed = client();
  const queues = structuredClone(fixture.queues);
  const entry = queues.result.queues[0];
  Object.assign(entry, { counts: {}, mode: "consumer" });
  const empty = structuredClone(fixture.items);
  empty.result.items = [];
  managed.operation.mockResolvedValueOnce(queues).mockResolvedValueOnce(empty);
  render(
    <ManagedWorkItems
      workspaceId={fixture.workspace}
      sessionKey="empty-generic"
      client={managed}
    />,
  );
  fireEvent.click(
    await screen.findByRole("button", { name: /Invoice review/ }),
  );
  expect(
    await screen.findByText("No items visible in this queue."),
  ).toBeInTheDocument();
  expect(screen.getByText(/No state counts returned/)).toBeInTheDocument();
});

it("does not turn child Work Item references into Run controls", async () => {
  const managed = client();
  const item = structuredClone(fixture.item);
  const child = "00000000-0000-0000-0000-000000000001";
  Object.assign(item.result.item, { child_ids: [child], run_ids: [] });
  managed.operation
    .mockResolvedValueOnce(fixture.queues)
    .mockResolvedValueOnce(fixture.items)
    .mockResolvedValueOnce(item);
  render(
    <ManagedWorkItems
      workspaceId={fixture.workspace}
      sessionKey="child-only"
      client={managed}
    />,
  );
  fireEvent.click(
    await screen.findByRole("button", { name: /Invoice review/ }),
  );
  fireEvent.click(
    await screen.findByRole("button", {
      name: new RegExp(item.result.item.id),
    }),
  );
  expect(
    await screen.findByLabelText("Work Item references"),
  ).toHaveTextContent(child);
  expect(
    screen.queryByRole("button", { name: /Inspect Run/ }),
  ).not.toBeInTheDocument();
});
