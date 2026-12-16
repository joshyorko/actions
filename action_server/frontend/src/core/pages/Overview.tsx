import { Link } from "react-router-dom";
import { useActionServerContext } from "@/shared/context/actionServerContext";
import { useAnalyticsSummary } from "@/queries/analytics";
import { RuntimeApiError } from "@/shared/runtime-api";
import { RunStatus } from "@/shared/types";

const statusLabels: Record<RunStatus, string> = {
  [RunStatus.NOT_RUN]: "Not run",
  [RunStatus.RUNNING]: "Running",
  [RunStatus.PASSED]: "Passed",
  [RunStatus.FAILED]: "Failed",
  [RunStatus.CANCELLED]: "Cancelled",
};

const allTimeStatuses = [
  ["Running", "running"],
  ["Failed", "failed"],
  ["Not run", "not_run"],
  ["Passed", "passed"],
  ["Cancelled", "cancelled"],
] as const;
const allTimeKeys = [...allTimeStatuses.map(([, key]) => key), "other"] as const;

export const OverviewPage = () => {
  const { loadedActions, loadedRuns, loadedServerConfig } =
    useActionServerContext();
  const totalQuery = useAnalyticsSummary();
  const statusCounts = totalQuery.data?.status_counts;
  const hasStatusCounts =
    statusCounts &&
    allTimeKeys.every(
      (key) =>
        Number.isSafeInteger(statusCounts[key]) && statusCounts[key] >= 0,
    ) &&
    allTimeKeys.reduce((sum, key) => sum + statusCounts[key], 0) ===
      totalQuery.data?.total_runs;
  const totalIssue = totalQuery.error
    ? sourceError(
        "Total Runs",
        totalQuery.error instanceof RuntimeApiError
          ? totalQuery.error.status
          : undefined,
      )
    : null;
  const totalUpdate =
    !totalIssue && totalQuery.dataUpdatedAt
      ? new Date(totalQuery.dataUpdatedAt)
      : null;
  const unavailable = Boolean(loadedServerConfig.errorMessage);
  const runIssue =
    loadedRuns.errorMessage !== undefined
      ? sourceError("Run History", loadedRuns.errorStatus)
      : null;
  const catalogIssue =
    loadedActions.errorMessage !== undefined
      ? sourceError("action packages", loadedActions.errorStatus)
      : null;
  const runs = runIssue ? [] : (loadedRuns.data ?? []);
  const latestFailure = runs.find((run) => run.status === RunStatus.FAILED);
  const lastUpdate =
    !runIssue && loadedRuns.updatedAt ? new Date(loadedRuns.updatedAt) : null;
  const feedMessages = {
    connected: "Live updates connected",
    connecting: "Connecting to live updates",
    reconnecting: "Reconnecting to live updates",
    offline: "Live updates are offline",
    disconnected: "Live updates disconnected",
  };
  const counts = new Map<RunStatus, number>();
  for (const run of runs) {
    counts.set(run.status, (counts.get(run.status) ?? 0) + 1);
  }

  if (unavailable) {
    return (
      <section
        className="mx-auto max-w-5xl p-6"
        aria-labelledby="runtime-unavailable-title"
      >
        <p className="text-sm font-medium text-muted-foreground">
          Actions Runtime
        </p>
        <h1
          id="runtime-unavailable-title"
          className="mt-2 text-3xl font-semibold"
        >
          Runtime unavailable
        </h1>
        <p className="mt-3 max-w-xl text-muted-foreground">
          Runtime configuration could not be loaded. Check the server connection
          and try again.
        </p>
      </section>
    );
  }

  return (
    <section className="mx-auto max-w-5xl p-6" aria-labelledby="overview-title">
      <header className="mb-8">
        <p className="text-sm font-medium text-muted-foreground">
          Actions Runtime
        </p>
        <h1 id="overview-title" className="mt-2 text-3xl font-semibold">
          Overview
        </h1>
        <p className="mt-3 max-w-2xl text-muted-foreground">
          Check recent activity and open Run History to inspect an individual
          run.
        </p>
        <div className="mt-3 flex flex-wrap items-center gap-3 text-sm text-muted-foreground">
          {loadedRuns.livePhase && (
            <p role="status">{feedMessages[loadedRuns.livePhase]}</p>
          )}
          {lastUpdate && (
            <span>
              Last Run update{" "}
              <time
                aria-label="Last Run update"
                dateTime={lastUpdate.toISOString()}
              >
                {lastUpdate.toLocaleString()}
              </time>
            </span>
          )}
          {loadedRuns.refresh && (
            <button
              className="focus-ring underline"
              type="button"
              disabled={loadedRuns.refreshing}
              onClick={loadedRuns.refresh}
            >
              {loadedRuns.refreshing ? "Refreshing…" : "Refresh runs"}
            </button>
          )}
        </div>
      </header>
      {loadedServerConfig.isPending ? (
        <p role="status" className="text-muted-foreground">
          Loading Runtime data…
        </p>
      ) : (
        <div className="space-y-6">
          {latestFailure && (
            <section aria-labelledby="attention-heading">
              <h2 id="attention-heading" className="text-xl font-semibold">
                Needs attention
              </h2>
              <Link
                className="focus-ring underline"
                to={`/logs/${encodeURIComponent(latestFailure.id)}`}
              >
                Investigate failed Run #{latestFailure.numbered_id}
              </Link>
              <p className="text-sm text-muted-foreground">
                Most recent failure in the loaded history.
              </p>
            </section>
          )}
          <section aria-labelledby="total-runs-heading">
            <h2 id="total-runs-heading" className="text-xl font-semibold">
              Total Runs
            </h2>
            {totalIssue ? (
              <p role="status">
                {totalIssue}{" "}
                <button
                  className="focus-ring underline"
                  type="button"
                  onClick={() => void totalQuery.refetch()}
                >
                  Retry Total Runs
                </button>
              </p>
            ) : totalQuery.isPending || !totalQuery.data ? (
              <p role="status">Loading Total Runs…</p>
            ) : (
              <>
                <Link className="focus-ring underline" to="/runs">
                  {totalQuery.data.total_runs.toLocaleString()} all-time Runs
                </Link>
                <p className="text-sm text-muted-foreground">
                  Analytics excludes pinned Runs and refreshes independently of
                  loaded history.
                </p>
                {hasStatusCounts && statusCounts ? (
                  <div
                    role="group"
                    aria-label="All-time Run status"
                    className="mt-3 grid gap-3 sm:grid-cols-3"
                  >
                    {allTimeStatuses.map(([label, status]) => (
                      <Link
                        key={status}
                        to={`/runs?status=${status}`}
                        className="flex items-center justify-between rounded-xl border border-border px-4 py-3 focus-ring hover:bg-muted/50"
                      >
                        <span>{label}</span>
                        <span className="text-2xl font-semibold tabular-nums">
                          {statusCounts[status].toLocaleString()}
                        </span>
                      </Link>
                    ))}
                    <p className="rounded-xl border border-border px-4 py-3">
                      Other / unknown {statusCounts.other.toLocaleString()}
                    </p>
                  </div>
                ) : (
                  <p className="text-sm text-muted-foreground">
                    {statusCounts
                      ? "All-time status counts unavailable."
                      : "All-time status counts unsupported on this Runtime."}
                  </p>
                )}
                <p className="text-sm text-muted-foreground">
                  “Not run” counts Runs that have yet to start.
                </p>
                {totalUpdate && (
                  <p className="text-sm text-muted-foreground">
                    Updated{" "}
                    <time
                      aria-label="Total Runs update"
                      dateTime={totalUpdate.toISOString()}
                    >
                      {totalUpdate.toLocaleString()}
                    </time>
                  </p>
                )}
              </>
            )}
          </section>
          <p className="text-sm text-muted-foreground">
            Pending approvals unavailable. This view has no managed Workspace
            session.
          </p>
          {runs.length > 0 && (
            <section aria-labelledby="status-heading">
              <h2 id="status-heading" className="text-xl font-semibold">
                Loaded Run status
              </h2>
              <p className="mt-1 text-sm text-muted-foreground">
                Counts cover the {runs.length} loaded runs. Open a status to
                search all accessible history.
              </p>
              <div className="mt-3 grid gap-3 sm:grid-cols-3">
                {(
                  [
                    RunStatus.RUNNING,
                    RunStatus.FAILED,
                    RunStatus.NOT_RUN,
                  ] as const
                ).map((status) => (
                  <Link
                    key={status}
                    to={`/runs?status=${RunStatus[status].toLowerCase()}`}
                    className="flex items-center justify-between rounded-xl border border-border px-4 py-3 focus-ring hover:bg-muted/50"
                  >
                    <span>{statusLabels[status]}</span>
                    <span className="text-2xl font-semibold tabular-nums">
                      {counts.get(status) ?? 0}
                    </span>
                  </Link>
                ))}
              </div>
            </section>
          )}
          <section aria-labelledby="activity-heading">
            <div className="flex items-center justify-between gap-2">
              <h2 id="activity-heading" className="text-xl font-semibold">
                Recent activity
              </h2>
              <Link className="text-sm underline focus-ring" to="/runs">
                Run History
              </Link>
            </div>
            {runIssue || loadedRuns.isPending ? (
              <p role="status" className="mt-2 text-muted-foreground">
                {runIssue ?? "Loading Run History…"}
              </p>
            ) : !runs.length ? (
              <p className="mt-2 text-muted-foreground">
                No runs in the loaded history
              </p>
            ) : (
              <ol className="mt-2 divide-y divide-border">
                {runs.slice(0, 5).map((run) => {
                  const date = new Date(run.start_time);
                  return (
                    <li key={run.id}>
                      <Link
                        className="grid gap-1 rounded-md py-3 focus-ring hover:bg-muted/50 sm:grid-cols-[1fr_auto] sm:gap-x-4"
                        to={`/logs/${encodeURIComponent(run.id)}`}
                      >
                        <span className="break-words font-medium">
                          Run #{run.numbered_id} ·{" "}
                          {run.run_type === "robot"
                            ? run.robot_task_name || "Robot"
                            : run.action_name || "Action"}
                        </span>
                        <span>{statusLabels[run.status] ?? "Unknown"}</span>
                        <span className="text-sm text-muted-foreground">
                          Created{" "}
                          {Number.isNaN(date.valueOf()) ? (
                            "time unavailable"
                          ) : (
                            <time dateTime={date.toISOString()}>
                              {date.toLocaleString()}
                            </time>
                          )}
                        </span>
                      </Link>
                    </li>
                  );
                })}
              </ol>
            )}
          </section>
          <Link
            to="/actions"
            className="block rounded-xl border border-border p-5 transition-colors hover:bg-muted/50 focus-ring"
          >
            <h2 className="font-medium">Actions</h2>
            {catalogIssue || loadedActions.isPending ? (
              <p role="status" className="mt-2 text-muted-foreground">
                {catalogIssue ?? "Loading action packages…"}
              </p>
            ) : (
              <>
                <p className="mt-2 text-2xl font-semibold">
                  {loadedActions.data?.length ?? 0}
                </p>
                <p className="mt-1 text-sm text-muted-foreground">
                  {loadedActions.data?.length
                    ? "Available action packages"
                    : "No actions available"}
                </p>
              </>
            )}
          </Link>
        </div>
      )}
    </section>
  );
};

function sourceError(
  source: "Run History" | "action packages" | "Total Runs",
  status?: number,
) {
  if (status === 401 || status === 403) return `Access to ${source} denied.`;
  const label = source === "action packages" ? "Action packages" : source;
  if (status === 404 || status === 501)
    return `${label} unsupported on this Runtime.`;
  return `${label} unavailable.`;
}
