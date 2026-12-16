import { API_BASE_URL } from "./constants";
import type { ActionPackage, Run, RunSummary, ServerConfig } from "./types";

export type RuntimeActionRunRequest = {
  actionPackageName: string;
  actionName: string;
  args: Record<string, unknown>;
  apiKey?: string;
  workItemQueue?: string;
};

export type RuntimeActionRunResponse = {
  run_id?: string;
  request_id?: string;
  [key: string]: unknown;
};

export type CancelRuntimeRunResponse = "cancelled" | "not-running";

export class RuntimeApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "RuntimeApiError";
  }
}

const toKebabCase = (value: string) =>
  value.replace(/[\s_]+/g, "-").toLowerCase();

const requestJson = async <T>(
  path: string,
  init: RequestInit = {},
): Promise<T> => {
  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, {
      ...init,
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        ...init.headers,
      },
    });
  } catch (error) {
    if (init.signal?.aborted) throw error;
    throw new RuntimeApiError(
      0,
      "Could not reach the Runtime. Check the connection and try again.",
    );
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const detailMessage =
      typeof body.detail === "string"
        ? body.detail
        : body.detail && typeof body.detail.message === "string"
          ? body.detail.message
          : undefined;
    const message =
      detailMessage ||
      (typeof body.message === "string" ? body.message : response.statusText);
    throw new RuntimeApiError(
      response.status,
      message.slice(0, 512),
    );
  }
  try {
    return (await response.json()) as T;
  } catch (error) {
    if (init.signal?.aborted) throw error;
    throw new RuntimeApiError(
      response.status,
      "Runtime returned invalid or incomplete JSON. Refresh and try again.",
    );
  }
};

export const listRuntimeActions = (signal?: AbortSignal) =>
  requestJson<ActionPackage[]>("/api/actionPackages", { signal });

export type NativeMcpCatalogEntry = {
  name: string;
  package: string;
  action: string;
  catalog_callable: boolean;
  input_schema_available: boolean;
  output_schema_available: boolean;
  schema_truncated?: boolean;
};

export type NativeMcpCatalogSearch = {
  revision: string;
  catalog_truncated: boolean;
  next_page_token: string | null;
  stale: boolean;
  results: NativeMcpCatalogEntry[];
};

export type NativeMcpCatalogDescribe = {
  revision: string;
  stale: boolean;
  missing: string[];
  results: Array<NativeMcpCatalogEntry & {
    input_schema: Record<string, unknown> | null;
    output_schema: Record<string, unknown> | null;
    schema_truncated: boolean;
  }>;
};

export const searchNativeMcpCatalog = (
  actionName: string,
  packageName: string,
  signal?: AbortSignal,
) => {
  // Use the package filter alone if tokenization could exceed the server's
  // budget. NativeCatalogStatus checks the complete returned identities.
  const query = /^[a-z0-9]+(?:_[a-z0-9]+){0,11}$/.test(actionName) && actionName.length <= 256
    ? actionName
    : "";
  return requestJson<NativeMcpCatalogSearch>("/api/catalog/v1/search", {
    method: "POST",
    signal,
    body: JSON.stringify({ query, package: packageName, limit: 50 }),
  });
};

export const describeNativeMcpCatalog = (
  names: string[],
  revision: string,
  signal?: AbortSignal,
) =>
  requestJson<NativeMcpCatalogDescribe>("/api/catalog/v1/describe", {
    method: "POST",
    signal,
    body: JSON.stringify({ names, revision }),
  });

export type RuntimeRunListOptions = {
  limit?: number;
  offset?: number;
  search?: string;
  day?: string;
  status?: string;
  action?: string;
  package?: string;
};

export const listRuntimeRuns = (
  runType = "all",
  signal?: AbortSignal,
  options: RuntimeRunListOptions = {},
) => {
  const query = new URLSearchParams({
    limit: String(options.limit ?? 200),
  });
  if (options.offset) query.set("offset", String(options.offset));
  if (runType !== "all") query.set("run_type", runType);
  for (const key of ["search", "day", "status", "action", "package"] as const) {
    const value = options[key];
    if (value && value !== "all") query.set(key, value);
  }
  return requestJson<RunSummary[]>(`/api/runs/summary?${query}`, { signal });
};

type RunMetadata = { id: string; numbered_id: number; status: RunSummary["status"]; start_time: string };

export const getRunMetadata = async (runId: string, signal?: AbortSignal): Promise<RunMetadata> => {
  const query = new URLSearchParams();
  for (const field of ['id', 'numbered_id', 'status', 'start_time']) query.append('fields', field);
  const data = await requestJson<unknown>(
    `/api/runs/${encodeURIComponent(runId)}/fields?${query}`,
    { signal },
  );
  if (!data || typeof data !== 'object' || !('id' in data) || data.id !== runId ||
      !('numbered_id' in data) || typeof data.numbered_id !== 'number' ||
      !('status' in data) || typeof data.status !== 'number' ||
      !('start_time' in data) || typeof data.start_time !== 'string') {
    throw new RuntimeApiError(0, 'Runtime returned invalid or incomplete run metadata.');
  }
  return data as RunMetadata;
};

export const getRuntimeRun = (runId: string, signal?: AbortSignal) =>
  requestJson<Run>(`/api/runs/${encodeURIComponent(runId)}`, { signal });

type ScheduleOrigin =
  | { state: "linked"; schedule_id: string; execution_id: string }
  | { state: "none" | "ambiguous" | "unavailable" };

export const getRunScheduleExecution = (runId: string, signal?: AbortSignal) =>
  requestJson<ScheduleOrigin>(
    `/api/runs/${encodeURIComponent(runId)}/schedule-execution`,
    { signal },
  );

export const getRuntimeConsole = (runId: string, signal?: AbortSignal) =>
  requestJson<{ text: string; truncated: boolean }>(
    `/api/runs/${encodeURIComponent(runId)}/console`,
    { signal },
  );

export const getRuntimeConfig = (signal?: AbortSignal) =>
  requestJson<ServerConfig>("/config", { signal });

export const runRuntimeAction = (
  payload: RuntimeActionRunRequest,
  signal?: AbortSignal,
) =>
  requestJson<RuntimeActionRunResponse>(
    `/api/actions/${toKebabCase(payload.actionPackageName)}/${toKebabCase(payload.actionName)}/run`,
    { method: "POST", body: JSON.stringify(payload.args), signal },
  );

export const cancelRuntimeRun = (runId: string, signal?: AbortSignal) =>
  requestJson<CancelRuntimeRunResponse>(
    `/api/runs/${encodeURIComponent(runId)}/cancel`,
    {
      method: "POST",
      signal,
    },
  );
