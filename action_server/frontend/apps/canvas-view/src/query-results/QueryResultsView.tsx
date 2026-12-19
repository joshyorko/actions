import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import type * as React from "react";

import "./query-results.css";
import { InvoiceReviewPanel } from "./InvoiceReviewPanel";
import type { InvoiceReviewAdapter } from "./review-contract";
import {
    ReconciliationCells,
    type InvoiceReconciliation,
} from "./invoice-reconciliation";

export type ArtifactHandle = string & {
    readonly __artifactHandle: unique symbol;
};

export interface QueryInput {
    query: string;
}

export interface QueryRow {
    id: string;
    title: string;
    category: string;
    reconciliation?: InvoiceReconciliation;
}

export interface QueryActionResult {
    reviewAvailable?: boolean;
    rows: QueryRow[];
    artifact: { handle: ArtifactHandle } | null;
    error: {
        code: "no_matches";
        message: "No records matched that query.";
    } | null;
    pagination?: { offset: number; nextOffset: number | null };
}

export type ArtifactStatus = "ready" | "processing" | "unavailable";

/**
 * Trusted host adapter injected by the application owner.
 *
 * These fixed methods do not accept client-selected tool names, binding IDs,
 * app IDs, revisions, URLs, or paths. The adapter must bind them to
 * server-owned authorization and dispatch policy.
 */
export interface QueryResultsAdapter {
    review?: InvoiceReviewAdapter;
    submitQuery(input: QueryInput): Promise<QueryActionResult>;
    getArtifactStatus(handle: ArtifactHandle): Promise<ArtifactStatus>;
    pageResult?(
        handle: ArtifactHandle,
        offset: number,
    ): Promise<QueryActionResult>;
    exportResult?(handle: ArtifactHandle): Promise<void>;
}

export interface HostToolResult {
    revision: number;
    result: QueryActionResult | null;
    unavailable?: boolean;
}

export interface HostToolInput {
    revision: number;
    query: string | null;
}

interface QueryResultsViewProps {
    adapter: QueryResultsAdapter;
    hostInput?: HostToolInput | null;
    hostResult?: HostToolResult | null;
    readOnly?: boolean;
}

const MAX_QUERY_CODE_POINTS = 64;
const NO_MATCHES_MESSAGE = "No records matched that query.";
const SEARCH_FAILURE_MESSAGE = "Unable to search right now. Try again.";
const ARTIFACT_FAILURE_MESSAGE = "Unable to check the result artifact.";

function queryValidationMessage(query: string): string | null {
    if (query.length === 0 || !/\S/u.test(query)) {
        return "Enter a search query containing at least one visible character.";
    }
    if (Array.from(query).length > MAX_QUERY_CODE_POINTS) {
        return `Use ${MAX_QUERY_CODE_POINTS} characters or fewer.`;
    }
    return null;
}

export function QueryResultsView({
    adapter,
    hostInput = null,
    hostResult = null,
    readOnly = false,
}: QueryResultsViewProps) {
    const [query, setQuery] = useState("");
    const [validationError, setValidationError] = useState<string | null>(null);
    const [actionError, setActionError] = useState<string | null>(null);
    const [result, setResult] = useState<QueryActionResult | null>(null);
    const [artifactStatus, setArtifactStatus] = useState<string | null>(null);
    const [isSearching, setIsSearching] = useState(false);
    const [isCheckingArtifact, setIsCheckingArtifact] = useState(false);
    const inputRef = useRef<React.ComponentRef<"input">>(null);
    const generationRef = useRef(0);
    const mountedRef = useRef(false);
    const currentResultRef = useRef<QueryActionResult | null>(null);
    const hostInputRevisionRef = useRef<number | null>(null);
    const comparisons =
        result?.rows.flatMap((row) =>
            row.reconciliation
                ? [{ title: row.title, value: row.reconciliation }]
                : [],
        ) ?? [];
    const isReconciliation =
        comparisons.length > 0 && comparisons.length === result?.rows.length;

    const replaceResult = useCallback(
        (nextResult: QueryActionResult | null) => {
            currentResultRef.current = nextResult;
            setResult(nextResult);
        },
        [],
    );

    useEffect(() => {
        mountedRef.current = true;
        return () => {
            mountedRef.current = false;
            generationRef.current += 1;
        };
    }, []);

    useEffect(() => {
        if (!hostInput || hostInputRevisionRef.current === hostInput.revision) {
            return;
        }
        hostInputRevisionRef.current = hostInput.revision;
        generationRef.current += 1;
        setQuery(hostInput.query ?? "");
        setValidationError(null);
        setActionError(null);
        replaceResult(null);
        setArtifactStatus(null);
        setIsCheckingArtifact(false);
        setIsSearching(false);
    }, [hostInput, replaceResult]);

    useEffect(() => {
        if (!hostResult) return;
        generationRef.current += 1;
        replaceResult(hostResult.result);
        setActionError(
            hostResult.unavailable
                ? "Result unavailable or access denied. Reopen the authorized result."
                : null,
        );
        setArtifactStatus(null);
        setIsSearching(false);
        setIsCheckingArtifact(false);
    }, [hostResult, replaceResult]);

    const readPinned = async (operation: "page" | "export") => {
        const previous = currentResultRef.current;
        const handle = previous?.artifact?.handle;
        if (!handle) return;
        const generation = ++generationRef.current;
        setIsSearching(true);
        setActionError(null);
        try {
            if (
                operation === "page" &&
                adapter.pageResult &&
                previous.pagination?.nextOffset != null
            ) {
                const next = await adapter.pageResult(
                    handle,
                    previous.pagination.nextOffset,
                );
                if (mountedRef.current && generationRef.current === generation)
                    replaceResult(next);
            } else if (operation === "export" && adapter.exportResult) {
                await adapter.exportResult(handle);
            }
        } catch {
            if (mountedRef.current && generationRef.current === generation) {
                replaceResult(null);
                setActionError(
                    "Result unavailable or access denied. Reopen the authorized result.",
                );
            }
        } finally {
            if (mountedRef.current && generationRef.current === generation)
                setIsSearching(false);
        }
    };

    const submit = async (event: FormEvent) => {
        event.preventDefault();
        const generation = ++generationRef.current;
        const error = queryValidationMessage(query);
        setValidationError(error);
        setActionError(null);
        setArtifactStatus(null);
        replaceResult(null);
        setIsCheckingArtifact(false);
        if (error) {
            inputRef.current?.focus();
            return;
        }

        setIsSearching(true);
        try {
            const nextResult = await adapter.submitQuery({ query });
            if (!mountedRef.current || generationRef.current !== generation) {
                return;
            }
            replaceResult(nextResult);
        } catch {
            if (!mountedRef.current || generationRef.current !== generation) {
                return;
            }
            // Adapter errors may include provider or transport details; keep those out
            // of the rendered view and provide a bounded recovery message.
            setActionError(SEARCH_FAILURE_MESSAGE);
        } finally {
            if (mountedRef.current && generationRef.current === generation) {
                setIsSearching(false);
            }
        }
    };

    const checkArtifact = async () => {
        const resultAtStart = currentResultRef.current;
        const generation = generationRef.current;
        const handle = resultAtStart?.artifact?.handle;
        if (!handle) {
            return;
        }

        const isCurrent = () =>
            mountedRef.current &&
            generationRef.current === generation &&
            currentResultRef.current === resultAtStart;

        setActionError(null);
        setArtifactStatus(null);
        setIsCheckingArtifact(true);
        try {
            const status = await adapter.getArtifactStatus(handle);
            if (!isCurrent()) {
                return;
            }
            if (readOnly && status === "unavailable") {
                replaceResult(null);
                setIsCheckingArtifact(false);
                setActionError(
                    "Result unavailable or access denied. Reopen the authorized result.",
                );
                return;
            }
            setArtifactStatus(
                status === "ready"
                    ? "Result artifact is ready."
                    : status === "processing"
                      ? "Result artifact is still processing."
                      : "Result artifact is unavailable.",
            );
        } catch {
            if (!isCurrent()) {
                return;
            }
            if (readOnly) {
                replaceResult(null);
                setIsCheckingArtifact(false);
                setActionError(
                    "Result unavailable or access denied. Reopen the authorized result.",
                );
            } else {
                setActionError(ARTIFACT_FAILURE_MESSAGE);
            }
        } finally {
            if (isCurrent()) {
                setIsCheckingArtifact(false);
            }
        }
    };

    const describedBy = validationError
        ? "query-help query-error"
        : "query-help";

    return (
        <main className="query-view" aria-labelledby="query-view-title">
            <header className="query-view__header">
                <p className="query-view__eyebrow">
                    {readOnly ? "Published result" : "Canvas fixture"}
                </p>
                <h1 id="query-view-title">
                    {readOnly ? "Invoice results" : "Search records"}
                </h1>
                <p className="query-view__intro">
                    {readOnly
                        ? "Review the pinned invoice result. Opening this view does not execute a query."
                        : "Search the sample catalog and review its matching records."}
                </p>
            </header>

            {!readOnly && (
                <section
                    className="query-view__panel"
                    aria-labelledby="query-form-title"
                >
                    <h2 id="query-form-title">Find records</h2>
                    <form
                        className="query-view__form"
                        noValidate
                        aria-busy={isSearching}
                        onSubmit={submit}
                    >
                        <label htmlFor="query-input">Search records</label>
                        <input
                            ref={inputRef}
                            id="query-input"
                            name="query"
                            type="text"
                            autoComplete="off"
                            required
                            maxLength={MAX_QUERY_CODE_POINTS * 2}
                            aria-invalid={validationError ? true : undefined}
                            aria-describedby={describedBy}
                            value={query}
                            disabled={isSearching}
                            onChange={(event) => {
                                generationRef.current += 1;
                                setQuery(event.currentTarget.value);
                                setValidationError(null);
                                setActionError(null);
                                replaceResult(null);
                                setArtifactStatus(null);
                                setIsCheckingArtifact(false);
                            }}
                        />
                        <p id="query-help" className="query-view__hint">
                            Enter up to 64 characters. Search terms stay within
                            this local fixture.
                        </p>
                        {validationError && (
                            <p
                                id="query-error"
                                className="query-view__error"
                                role="alert"
                            >
                                {validationError}
                            </p>
                        )}
                        <button
                            className="query-view__button query-view__button--primary"
                            type="submit"
                            disabled={isSearching}
                        >
                            {isSearching ? "Searching…" : "Search"}
                        </button>
                    </form>
                </section>
            )}

            <section
                className="query-view__panel query-view__results"
                aria-labelledby="results-title"
                aria-busy={isSearching || isCheckingArtifact}
            >
                <div className="query-view__section-heading">
                    <div>
                        <p className="query-view__eyebrow">Results</p>
                        <h2 id="results-title">
                            {isReconciliation
                                ? "Invoice reconciliation"
                                : "Records"}
                        </h2>
                    </div>
                    {result?.rows.length ? (
                        <span className="query-view__count">
                            {isReconciliation
                                ? `${comparisons.filter((row) => row.value.status === "matched").length} matched · ${comparisons.filter((row) => row.value.status === "discrepant").length} discrepant`
                                : `${result.rows.length} records`}
                        </span>
                    ) : null}
                </div>

                {readOnly && result?.artifact && (
                    <section
                        aria-label="Result identity and scope"
                        className="query-view__hint"
                    >
                        <h3>Result identity and scope</h3>
                        <p>
                            Result handle: <code>{result.artifact.handle}</code>
                        </p>
                        {result.pagination && (
                            <p>
                                Page offset: {result.pagination.offset} ·{" "}
                                {result.rows.length} rows shown
                            </p>
                        )}
                        <p>
                            Source, query identity and Run linkage are not
                            provided by this result.
                        </p>
                        <p>
                            Workspace and scope details are not provided. Access
                            is checked again when paging or exporting.
                        </p>
                    </section>
                )}

                {isSearching && (
                    <p
                        className="query-view__status"
                        role="status"
                        aria-live="polite"
                    >
                        {readOnly
                            ? "Loading result page…"
                            : "Searching records…"}
                    </p>
                )}
                {actionError && (
                    <p className="query-view__error" role="alert">
                        {actionError}
                    </p>
                )}
                {result?.error && (
                    <p className="query-view__error" role="alert">
                        {NO_MATCHES_MESSAGE}
                    </p>
                )}
                {result && !result.error && result.rows.length === 0 && (
                    <p className="query-view__empty" role="status">
                        {readOnly
                            ? "This published result contains no records."
                            : "No records to show yet. Try a search above."}
                    </p>
                )}
                {result && !result.error && result.rows.length > 0 && (
                    <div className="query-view__table-wrap" tabIndex={0}>
                        <table
                            className={
                                isReconciliation
                                    ? "query-view__reconciliation"
                                    : undefined
                            }
                        >
                            <caption className="query-view__sr-only">
                                {isReconciliation
                                    ? "Invoice reconciliation comparisons"
                                    : "Search results"}
                            </caption>
                            <thead>
                                <tr>
                                    {isReconciliation ? (
                                        [
                                            "Invoice and sources",
                                            "Status",
                                            "Expected (PO)",
                                            "Actual (invoice)",
                                            "Variance",
                                            "Discrepancies",
                                        ].map((label) => (
                                            <th scope="col" key={label}>
                                                {label}
                                            </th>
                                        ))
                                    ) : (
                                        <>
                                            <th scope="col">Title</th>
                                            <th scope="col">Category</th>
                                        </>
                                    )}
                                </tr>
                            </thead>
                            <tbody>
                                {isReconciliation
                                    ? comparisons.map((row) => (
                                          <tr key={row.value.source.invoice_id}>
                                              <ReconciliationCells
                                                  title={row.title}
                                                  value={row.value}
                                              />
                                          </tr>
                                      ))
                                    : result.rows.map((row) => (
                                          <tr key={row.id}>
                                              <th scope="row">{row.title}</th>
                                              <td
                                                  style={{
                                                      whiteSpace: "pre-line",
                                                  }}
                                              >
                                                  {row.category}
                                              </td>
                                          </tr>
                                      ))}
                            </tbody>
                        </table>
                    </div>
                )}

                {!result && !actionError && !isSearching && (
                    <p className="query-view__empty" role="status">
                        {readOnly
                            ? "No published result was provided by the host."
                            : "Search records to see matching results."}
                    </p>
                )}

                {result?.artifact && !result.error && (
                    <div className="query-view__artifact" aria-live="polite">
                        <div>
                            <h3>Result artifact</h3>
                            <p className="query-view__hint">
                                An opaque result handle is available. The handle
                                alone does not grant access.
                            </p>
                        </div>
                        <button
                            className="query-view__button"
                            type="button"
                            onClick={checkArtifact}
                            disabled={isCheckingArtifact}
                        >
                            {isCheckingArtifact
                                ? "Checking…"
                                : "Check artifact status"}
                        </button>
                        {adapter.exportResult && (
                            <button
                                className="query-view__button"
                                type="button"
                                disabled={isSearching}
                                onClick={() => readPinned("export")}
                            >
                                Export invoices
                            </button>
                        )}
                        {adapter.pageResult &&
                            result.pagination?.nextOffset != null && (
                                <button
                                    className="query-view__button"
                                    type="button"
                                    disabled={isSearching}
                                    onClick={() => readPinned("page")}
                                >
                                    Next page
                                </button>
                            )}
                    </div>
                )}
                {artifactStatus && (
                    <p className="query-view__status" role="status">
                        {artifactStatus}
                    </p>
                )}
            </section>
            {result?.reviewAvailable && result.artifact && adapter.review && (
                <InvoiceReviewPanel
                    key={result.artifact.handle}
                    handle={result.artifact.handle}
                    adapter={adapter.review}
                />
            )}
        </main>
    );
}
