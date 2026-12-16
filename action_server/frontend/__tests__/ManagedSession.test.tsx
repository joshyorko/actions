import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import "@testing-library/jest-dom/vitest";
import fixture from "./fixtures/managed-ui.json";
import { ManagedWorkItems } from "../src/core/components/workItems/ManagedWorkItems";

afterEach(cleanup);

it("drops inspected data and rechecks capabilities when the host session grant changes", async () => {
  const managed = {
    capabilities: vi.fn().mockResolvedValue(fixture.capabilities),
    operation: vi.fn().mockImplementation(async (command: { operation: string }) =>
      (({
        "queues.list": fixture.queues,
        "items.list": fixture.items,
        "items.get": fixture.item,
      }) as Record<string, unknown>)[command.operation],
    ),
  };
  const view = render(
    <ManagedWorkItems
      workspaceId={fixture.workspace}
      sessionKey="read-grant-v1"
      client={managed}
    />,
  );
  fireEvent.click(await screen.findByRole("button", { name: /Invoice review/ }));
  const itemId = fixture.item.result.item.id;
  fireEvent.click(await screen.findByRole("button", { name: new RegExp(itemId) }));
  expect(await screen.findByText(/business state: ready/i)).toBeInTheDocument();

  managed.capabilities.mockResolvedValue(fixture.denied as never);
  managed.capabilities.mockClear();
  managed.operation.mockClear();
  view.rerender(
    <ManagedWorkItems
      workspaceId={fixture.workspace}
      sessionKey="read-grant-revoked"
      client={managed}
    />,
  );
  expect(await screen.findByRole("alert")).toHaveTextContent(
    /unavailable or not authorized/i,
  );
  expect(managed.capabilities).toHaveBeenCalledTimes(1);
  expect(managed.operation).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: /Invoice review/ })).not.toBeInTheDocument();
  expect(screen.queryByText(new RegExp(itemId))).not.toBeInTheDocument();
});
