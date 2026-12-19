import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate, useParams } from "react-router-dom";
import { useRunMetadata } from "@/queries/runMetadata";

import { Button } from "@/core/components/ui/Button";
import { ErrorBanner } from "@/core/components/ui/ErrorBanner";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/core/components/ui/Table";
import { baseUrl, fetchRunArtifactsList } from "@/shared/api-client";
import { getRuntimeConsole, RuntimeApiError } from "@/shared/runtime-api";
import { ArtifactInfo, AsyncLoaded, RunStatus } from "@/shared/types";

const formatArtifactListError = (errorMessage: string): string => {
  if (/^(401|403)\b/.test(errorMessage)) {
    return "Access to artifacts is not authorized.";
  }
  if (/^404\b/.test(errorMessage)) {
    return "Artifacts are not available for this Run.";
  }
  return "Artifacts are temporarily unavailable. Check the Runtime connection and retry.";
};

const formatRunMetadataError = (error: unknown, runId: string): string => {
  if (error instanceof RuntimeApiError) {
    if (error.status === 401 || error.status === 403) {
      return "Access denied for this Run.";
    }
    if (error.status === 404) {
      return "Run not found or no longer available.";
    }
    return "Run details are temporarily unavailable. Check the Runtime connection and retry.";
  }
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return `Run ${runId} could not be found.`;
};

const formatBytes = (size: number) => {
  if (!size) {
    return "0 B";
  }
  const units = ["B", "KB", "MB", "GB"];
  const index = Math.min(
    Math.floor(Math.log(size) / Math.log(1024)),
    units.length - 1,
  );
  const value = size / 1024 ** index;
  return `${value.toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
};

export const ArtifactsPage = () => {
  const { runId } = useParams<{ runId: string }>();
  return <RunArtifacts key={runId} runId={runId} />;
};

const RunArtifacts = ({ runId }: { runId: string | undefined }) => {
  const navigate = useNavigate();
  const runQuery = useRunMetadata(runId ?? "");
  const [previewRunId, setPreviewRunId] = useState<string | null>(null);
  const [artifactState, setArtifactState] = useState<
    AsyncLoaded<ArtifactInfo[]>
  >({
    isPending: true,
    data: undefined,
  });

  const consoleAvailable = Boolean(
    artifactState.data?.some((item) => item.name === "__action_server_output.txt"),
  );
  const previewOpen = Boolean(runId && previewRunId === runId && consoleAvailable);

  const preview = useQuery({
    queryKey: ["run-console", runId],
    queryFn: ({ signal }) => getRuntimeConsole(runId!, signal),
    enabled: previewOpen,
    staleTime: 0,
  });

  const run = runQuery.data;
  const requestGeneration = useRef(0);
  const refreshArtifacts = useCallback(() => {
    if (!runId) return;
    const generation = ++requestGeneration.current;
    void fetchRunArtifactsList(encodeURIComponent(runId), (value) => {
      if (requestGeneration.current === generation) setArtifactState(value);
    });
  }, [runId]);

  useEffect(() => {
    if (!artifactState.isPending && !consoleAvailable) setPreviewRunId(null);
  }, [artifactState.isPending, consoleAvailable]);

  useEffect(() => {
    refreshArtifacts();
    return () => { requestGeneration.current += 1; };
  }, [refreshArtifacts]);

  if (!runId) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
        Select a run from the history to inspect artifacts.
      </div>
    );
  }

  if (runQuery.isPending) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
        Loading run metadata…
      </div>
    );
  }

  if (!run) {
    return (
      <div className="flex h-full items-center justify-center">
        <div className="max-w-md rounded-md border border-destructive/20 bg-destructive/5 p-6 text-center text-sm text-destructive">
          {formatRunMetadataError(runQuery.error, runId)}
          <div className="mt-4">
            <Button variant="secondary" onClick={() => navigate("/runs")}>
              Back to run history
            </Button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-foreground">Artifacts</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Download generated files or reports produced during the run
            execution.
          </p>
        </div>
        <Button variant="ghost" onClick={() => navigate("/runs")}>
          Back to run history
        </Button>
      </div>

      <div className="rounded-lg border border-border bg-card shadow-sm">
        <div className="border-b border-border p-4 text-sm text-muted-foreground">
          <span className="font-medium text-card-foreground">
            Run #{run.numbered_id}
          </span>
          <span className="mx-2 text-muted-foreground/50">•</span>
          {new Date(run.start_time).toLocaleString()}
          <span className="mx-2">•</span>
          {run.status === RunStatus.RUNNING || run.status === RunStatus.NOT_RUN
            ? "Provisional snapshot: artifacts may still change"
            : [
                  RunStatus.PASSED,
                  RunStatus.FAILED,
                  RunStatus.CANCELLED,
                ].includes(run.status)
              ? "Run ended: artifact snapshot"
              : "Artifact snapshot; Run status unknown"}
          {artifactState.data && (
            <span> • {artifactState.data.length} artifacts</span>
          )}
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              refreshArtifacts();
              void runQuery.refetch();
            }}
          >
            Refresh
          </Button>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => navigate(`/logs/${encodeURIComponent(runId)}`)}
          >
            Inspect run
          </Button>
        </div>
        {runQuery.error && (
          <div className="p-4" role="alert">
            Run status could not be refreshed. The displayed status may be out of date.
          </div>
        )}
        <div className="p-6">
          {artifactState.isPending ? (
            <div className="text-sm text-muted-foreground">
              Loading artifact list…
            </div>
          ) : artifactState.errorMessage ? (
            <div className="mb-4">
              <ErrorBanner
                message={formatArtifactListError(artifactState.errorMessage)}
              />
            </div>
          ) : !artifactState.data || artifactState.data.length === 0 ? (
            <div className="rounded-md border border-dashed border-border bg-muted/50 p-12 text-center text-sm text-muted-foreground">
              No artifacts are available in this snapshot.
            </div>
          ) : (
            <div className="rounded-md border border-border">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Name</TableHead>
                    <TableHead className="w-40 text-right">Size</TableHead>
                    <TableHead className="w-32 text-right">Download</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {artifactState.data.map((artifact) => (
                    <TableRow
                      key={artifact.name}
                      className="hover:bg-muted/50 transition-colors"
                    >
                      <TableCell className="font-mono text-sm text-foreground">
                        {artifact.name}
                      </TableCell>
                      <TableCell className="text-right text-sm text-muted-foreground">
                        {formatBytes(artifact.size_in_bytes)}
                      </TableCell>
                      <TableCell className="text-right">
                        {artifact.name === "__action_server_output.txt" && (
                          <Button
                            variant="ghost"
                            size="sm"
                            aria-expanded={previewOpen}
                            aria-controls="console-preview"
                            onClick={() =>
                              setPreviewRunId(previewOpen ? null : runId)
                            }
                          >
                            {previewOpen
                              ? "Close console preview"
                              : "Preview console"}
                          </Button>
                        )}
                        <Button asChild size="sm" variant="ghost">
                          <a
                            href={`${baseUrl}/api/runs/${encodeURIComponent(runId)}/artifacts/binary-content?artifact_name=${encodeURIComponent(artifact.name)}`}
                            download={artifact.name.split("/").pop()}
                            aria-label={`Download ${artifact.name}`}
                          >
                            Download
                          </a>
                        </Button>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
              {previewOpen && (
                <section id="console-preview" aria-label="Console preview" className="space-y-2 p-4">
                  <h2 className="font-semibold">Console preview snapshot</h2>
                  <Button variant="ghost" size="sm" onClick={() => void preview.refetch()}>
                    Refresh console preview
                  </Button>
                  {preview.isFetching ? (
                    <p>Loading console preview…</p>
                  ) : preview.error ? (
                    <div>
                      <ErrorBanner message={`Console preview unavailable: ${preview.error.message}`} />
                      <Button variant="ghost" size="sm" onClick={() => void preview.refetch()}>
                        Retry console preview
                      </Button>
                    </div>
                  ) : preview.data ? (
                    <>
                      {preview.data.truncated && (
                        <p>
                          Showing the last 256 KiB; earlier output is omitted.
                        </p>
                      )}
                      <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-words">
                        {preview.data.text || "Console output is empty."}
                      </pre>
                    </>
                  ) : null}
                </section>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
