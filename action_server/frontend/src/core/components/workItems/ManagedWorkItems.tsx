import { useEffect, useRef, useState } from "react";

type ManagedClient = {
  capabilities(workspaceId: string, signal: AbortSignal): Promise<unknown>;
  operation(
    command: Record<string, unknown>,
    signal: AbortSignal,
  ): Promise<unknown>;
};

type QueueRef = {
  workspace_id: string;
  deployment: {
    workspace_id: string;
    deployment_id: string;
    revision_id: string;
  };
  queue_id: string;
};
type Queue = {
  queue: QueueRef;
  label: string;
  mode: string;
  permissions: string[];
};
type Item = {
  id: string;
  queue: QueueRef;
  queue_state: string;
  business_state: string;
  parent_id: string | null;
  run_ids: string[];
  child_ids: string[];
  review_id: string | null;
  claim: { epoch: number } | null;
  lease_deadline_ms: string | null;
  delivery_count: number;
};
const schema = "actions.managed-work-items/v1";
const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const bounded = (value: unknown): value is string =>
  typeof value === "string" && value.length > 0 && value.length <= 4096;
const strings = (value: unknown): value is string[] =>
  Array.isArray(value) && value.length <= 100 && value.every(bounded);
const canonicalId = (value: unknown): value is string =>
  typeof value === "string" &&
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value);
const optionalId = (value: unknown): value is string | null =>
  value === null || canonicalId(value);
const ids = (value: unknown): value is string[] =>
  Array.isArray(value) && value.length <= 100 && value.every(canonicalId);
function queueRef(value: unknown, workspace: string): value is QueueRef {
  if (!record(value) || !record(value.deployment)) return false;
  return (
    value.workspace_id === workspace &&
    value.deployment.workspace_id === workspace &&
    bounded(value.queue_id) &&
    bounded(value.deployment.deployment_id) &&
    bounded(value.deployment.revision_id)
  );
}
function sameQueue(a: QueueRef, b: QueueRef): boolean {
  return (
    a.workspace_id === b.workspace_id &&
    a.queue_id === b.queue_id &&
    a.deployment.workspace_id === b.deployment.workspace_id &&
    a.deployment.deployment_id === b.deployment.deployment_id &&
    a.deployment.revision_id === b.deployment.revision_id
  );
}
function result(value: unknown, operation: string): Record<string, unknown> {
  if (
    !record(value) ||
    value.schema_version !== schema ||
    value.operation !== operation ||
    !record(value.result)
  )
    throw new Error("invalid managed response");
  return value.result;
}
function claimMatches(value: Record<string, unknown>, queue: QueueRef) {
  const claim = value.claim;
  const deadline = value.lease_deadline_ms;
  if (claim === null) return deadline === null;
  return (
    record(claim) &&
    claim.item_id === value.id &&
    canonicalId(claim.owner_id) &&
    queueRef(claim.queue, queue.workspace_id) &&
    sameQueue(claim.queue, queue) &&
    typeof claim.epoch === "number" &&
    Number.isInteger(claim.epoch) &&
    claim.epoch > 0 &&
    claim.epoch <= 2147483647 &&
    typeof deadline === "string" &&
    /^[0-9]{1,20}$/.test(deadline)
  );
}
function deadlineText(value: string) {
  const date = new Date(Number(value));
  return Number.isNaN(date.valueOf())
    ? `${value} ms since epoch`
    : date.toISOString();
}
function item(value: unknown, queue: QueueRef): value is Item {
  return (
    record(value) &&
    canonicalId(value.id) &&
    claimMatches(value, queue) &&
    typeof value.delivery_count === "number" &&
    Number.isInteger(value.delivery_count) &&
    value.delivery_count >= 0 &&
    value.delivery_count <= 2147483647 &&
    bounded(value.queue_state) &&
    bounded(value.business_state) &&
    optionalId(value.parent_id) &&
    optionalId(value.review_id) &&
    ids(value.run_ids) &&
    ids(value.child_ids) &&
    queueRef(value.queue, queue.workspace_id) &&
    sameQueue(value.queue, queue)
  );
}

/** Host supplies an already-authorized in-memory client; change sessionKey whenever identity or grants change. */
export function ManagedWorkItems({
  workspaceId,
  sessionKey,
  client,
}: {
  workspaceId: string;
  sessionKey: string;
  client: ManagedClient;
}) {
  return (
    <ManagedView
      key={`${workspaceId}:${sessionKey}`}
      workspaceId={workspaceId}
      client={client}
    />
  );
}

function ManagedView({
  workspaceId,
  client,
}: {
  workspaceId: string;
  client: ManagedClient;
}) {
  const [queues, setQueues] = useState<Queue[]>([]);
  const [items, setItems] = useState<Item[]>([]);
  const [selected, setSelected] = useState<Item | null>(null);
  const [operations, setOperations] = useState<string[]>([]);
  const [message, setMessage] = useState("Loading managed Work Items…");
  const [failed, setFailed] = useState(false);
  const [more, setMore] = useState(false);
  const active = useRef<AbortController | null>(null);
  function begin() {
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    return controller;
  }
  function deny(controller: AbortController) {
    if (controller.signal.aborted) return;
    setQueues([]);
    setItems([]);
    setSelected(null);
    setOperations([]);
    setMore(false);
    setFailed(true);
    setMessage("Managed Work Items unavailable or not authorized.");
  }
  useEffect(() => {
    const controller = begin();
    setQueues([]);
    setItems([]);
    setSelected(null);
    setOperations([]);
    setMore(false);
    setFailed(false);
    setMessage("Loading managed Work Items…");
    void (async () => {
      try {
        const caps = await client.capabilities(workspaceId, controller.signal);
        if (
          !record(caps) ||
          caps.schema_version !== schema ||
          caps.workspace_id !== workspaceId ||
          !strings(caps.operations) ||
          !strings(caps.permissions) ||
          !caps.permissions.includes("work_items.read") ||
          !caps.operations.includes("queues.list")
        )
          throw new Error("not authorized");
        const page = result(
          await client.operation(
            {
              operation: "queues.list",
              workspace_id: workspaceId,
              limit: 50,
            },
            controller.signal,
          ),
          "queues.list",
        );
        if (
          !Array.isArray(page.queues) ||
          page.queues.length > 100 ||
          !page.queues.every(
            (entry) =>
              record(entry) &&
              queueRef(entry.queue, workspaceId) &&
              bounded(entry.label) &&
              bounded(entry.mode) &&
              strings(entry.permissions) &&
              entry.permissions.includes("work_items.read"),
          )
        )
          throw new Error("invalid queues");
        if (controller.signal.aborted) return;
        setOperations(caps.operations);
        setQueues(page.queues as Queue[]);
        setMore(Boolean(page.next_cursor));
        setMessage(page.queues.length ? "" : "No managed queues visible.");
      } catch {
        deny(controller);
      }
    })();
    return () => active.current?.abort();
  }, [client, workspaceId]);
  async function openQueue(queue: Queue) {
    if (!operations.includes("items.list")) return;
    const controller = begin();
    setItems([]);
    setSelected(null);
    setMore(false);
    setMessage("Loading items…");
    try {
      const page = result(
        await client.operation(
          { operation: "items.list", queue: queue.queue, limit: 50 },
          controller.signal,
        ),
        "items.list",
      );
      if (
        !Array.isArray(page.items) ||
        page.items.length > 100 ||
        !page.items.every((entry) => item(entry, queue.queue))
      )
        throw new Error("invalid items");
      if (controller.signal.aborted) return;
      setItems(page.items as Item[]);
      setMore(Boolean(page.next_cursor));
      setMessage(page.items.length ? "" : "No items visible in this queue.");
    } catch {
      deny(controller);
    }
  }
  async function inspect(entry: Item) {
    if (!operations.includes("items.get")) return;
    const controller = begin();
    setSelected(null);
    setMessage("Loading item…");
    try {
      const data = result(
        await client.operation(
          {
            operation: "items.get",
            queue: entry.queue,
            item_id: entry.id,
          },
          controller.signal,
        ),
        "items.get",
      );
      if (!item(data.item, entry.queue) || data.item.id !== entry.id)
        throw new Error("invalid item");
      if (controller.signal.aborted) return;
      setSelected(data.item);
      setMessage("");
    } catch {
      deny(controller);
    }
  }
  return (
    <section aria-label="Managed Work Items">
      <h2>Managed Work Items</h2>
      <p>Workspace: {workspaceId}</p>
      {message && <p role={failed ? "alert" : "status"}>{message}</p>}
      {queues.map((q) => (
        <div
          key={`${q.queue.deployment.deployment_id}:${q.queue.deployment.revision_id}:${q.queue.queue_id}`}
        >
          <button
            type="button"
            disabled={!operations.includes("items.list")}
            onClick={() => void openQueue(q)}
          >
            {q.label} ({q.mode})
          </button>
        </div>
      ))}
      {items.map((entry) => (
        <div key={entry.id}>
          <button
            type="button"
            disabled={!operations.includes("items.get")}
            onClick={() => void inspect(entry)}
          >
            {entry.id} — {entry.queue_state}
          </button>
        </div>
      ))}
      {selected && (
        <div>
          <p>Item: {selected.id}</p>
          <p>Queue state: {selected.queue_state}</p>
          <p>Business state: {selected.business_state}</p>
          <p>Deliveries recorded: {selected.delivery_count}</p>
          {selected.claim && selected.lease_deadline_ms ? (
            <p>
              Claim epoch {selected.claim.epoch} · Recorded deadline{" "}
              {deadlineText(selected.lease_deadline_ms)}
            </p>
          ) : (
            <p>No claim in this snapshot.</p>
          )}
          <section aria-label="Work Item references">
            <h3>Workflow references</h3>
            {selected.review_id && (
              <p>
                Review ID: <code>{selected.review_id}</code>
              </p>
            )}
            {selected.parent_id && (
              <p>
                Parent item ID: <code>{selected.parent_id}</code>
              </p>
            )}
            {selected.run_ids.length > 0 && (
              <p>
                Run IDs:{" "}
                {selected.run_ids.map((id) => (
                  <code key={id}>{id} </code>
                ))}
              </p>
            )}
            {selected.child_ids.length > 0 && (
              <p>
                Child item IDs:{" "}
                {selected.child_ids.map((id) => (
                  <code key={id}>{id} </code>
                ))}
              </p>
            )}
            {!selected.review_id &&
              !selected.parent_id &&
              selected.run_ids.length === 0 &&
              selected.child_ids.length === 0 && (
                <p>No linked review, Run, parent, or child references.</p>
              )}
          </section>
        </div>
      )}
      {more && <p>More results exist; this view shows only the first page.</p>}
    </section>
  );
}
