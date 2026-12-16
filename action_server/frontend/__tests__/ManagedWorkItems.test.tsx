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
