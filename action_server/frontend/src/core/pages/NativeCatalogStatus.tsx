import { useEffect, useState } from "react";

import {
    describeNativeMcpCatalog,
    RuntimeApiError,
    searchNativeMcpCatalog,
    type NativeMcpCatalogEntry,
} from "../../shared/runtime-api";

type Props = {
    packageName: string;
    actionName: string;
};

type CatalogState =
    | { kind: "loading" }
    | { kind: "unavailable"; message: string }
    | { kind: "missing" }
    | { kind: "partial" }
    | { kind: "stale" }
    | {
          kind: "ready";
          revision: string;
          partial: boolean;
          entries: NativeMcpCatalogEntry[];
      };

const errorMessage = (error: unknown) =>
    error instanceof RuntimeApiError && [401, 403].includes(error.status)
        ? "You do not have access to the native catalog."
        : "The native catalog response could not be read.";

export const NativeCatalogStatus = ({ packageName, actionName }: Props) => {
    const [state, setState] = useState<CatalogState>({ kind: "loading" });
    const [generation, setGeneration] = useState(0);

    useEffect(() => {
        const controller = new AbortController();
        setState({ kind: "loading" });

        const load = async () => {
            try {
                const search = await searchNativeMcpCatalog(
                    actionName,
                    packageName,
                    controller.signal,
                );
                if (controller.signal.aborted) return;
                const entries = search.results.filter(
                    (entry) =>
                        entry.package === packageName &&
                        entry.action === actionName,
                );
                if (search.stale) {
                    setState({ kind: "stale" });
                    return;
                }
                const partial =
                    search.catalog_truncated || Boolean(search.next_page_token);
                if (entries.length === 0) {
                    setState({ kind: partial ? "partial" : "missing" });
                    return;
                }
                // The describe endpoint accepts at most 16 exact tool names.
                const selected = entries.slice(0, 16);
                const described = await describeNativeMcpCatalog(
                    selected.map((entry) => entry.name),
                    search.revision,
                    controller.signal,
                );
                if (controller.signal.aborted) return;
                if (
                    described.stale ||
                    described.revision !== search.revision ||
                    described.missing.length > 0 ||
                    described.results.length !== selected.length ||
                    described.results.some(
                        (entry, index) =>
                            entry.name !== selected[index].name ||
                            entry.package !== packageName ||
                            entry.action !== actionName,
                    )
                ) {
                    setState({ kind: "stale" });
                    return;
                }
                setState({
                    kind: "ready",
                    revision: described.revision,
                    partial: partial || entries.length > selected.length,
                    entries: described.results,
                });
            } catch (error) {
                if (!controller.signal.aborted) {
                    setState({
                        kind: "unavailable",
                        message: errorMessage(error),
                    });
                }
            }
        };

        void load();
        return () => controller.abort();
    }, [actionName, packageName, generation]);

    return (
        <section
            aria-label="Native MCP catalog status"
            className="space-y-2 rounded-md border border-border p-3 text-sm"
        >
            <div className="flex items-center justify-between gap-2">
                <h3 className="font-medium">Native MCP catalog</h3>
                <button
                    type="button"
                    disabled={state.kind === "loading"}
                    className="underline disabled:opacity-50"
                    onClick={() => setGeneration((value) => value + 1)}
                >
                    Refresh catalog
                </button>
            </div>
            {state.kind === "loading" ? (
                <p role="status">Loading catalog metadata…</p>
            ) : null}
            {state.kind === "unavailable" ? (
                <p role="status">{state.message}</p>
            ) : null}
            {state.kind === "missing" ? (
                <p role="status">No matching ordinary MCP tool was found.</p>
            ) : null}
            {state.kind === "partial" ? (
                <p role="status">
                    The catalog response is partial. Membership is unknown.
                </p>
            ) : null}
            {state.kind === "stale" ? (
                <p role="status">
                    The catalog changed during inspection. Refresh the catalog
                    to load its current revision.
                </p>
            ) : null}
            {state.kind === "ready" ? (
                <>
                    <p>
                        Catalog revision:{" "}
                        <code className="break-all font-mono">
                            {state.revision}
                        </code>
                    </p>
                    {state.partial ? (
                        <p role="status">Only part of the catalog is shown.</p>
                    ) : null}
                    <ul className="space-y-2">
                        {state.entries.map((entry) => (
                            <li key={entry.name} className="space-y-1">
                                <p className="break-all font-mono">
                                    {entry.name}
                                </p>
                                <p>
                                    {entry.catalog_callable
                                        ? "Available through catalog_call"
                                        : "Direct tool only. catalog_call is unavailable."}
                                </p>
                                <p>
                                    Input schema:{" "}
                                    {entry.input_schema_available
                                        ? "available"
                                        : "unavailable"}
                                </p>
                                <p>
                                    Output schema:{" "}
                                    {entry.output_schema_available
                                        ? "available"
                                        : "unavailable"}
                                </p>
                                {entry.schema_truncated ? (
                                    <p role="status">
                                        Schema metadata is truncated.
                                    </p>
                                ) : null}
                            </li>
                        ))}
                    </ul>
                </>
            ) : null}
        </section>
    );
};
