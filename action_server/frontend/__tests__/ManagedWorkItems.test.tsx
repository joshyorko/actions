import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import fixture from "./fixtures/managed-ui.json";
import { ManagedWorkItems } from "../src/core/components/workItems/ManagedWorkItems";

afterEach(() => vi.restoreAllMocks());
const client = () => ({
  capabilities: vi.fn().mockResolvedValue(fixture.capabilities),
  operation: vi
    .fn()
    .mockImplementation(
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
