import { useEffect, useState, useRef, type KeyboardEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useNavigate, useParams } from 'react-router-dom';

import { Button } from '@/core/components/ui/Button';
import { Loading } from '@/core/components/ui/Loading';
import { ErrorBanner } from '@/core/components/ui/ErrorBanner';
import { baseUrl } from '@/shared/api-client';
import { cancelRuntimeRun, getRunScheduleExecution, getRuntimeConsole, getRuntimeRun, RuntimeApiError } from '@/shared/runtime-api';
import { runtimeQueryKeys } from '@/shared/runtime-query-keys';
import { RunStatus } from '@/shared/types';
import { Badge } from '@/core/components/ui/Badge';
import { cn } from '@/shared/utils/cn';
import { copyToClipboard } from '@/shared/utils/helpers';
import { useRunMetadata } from '@/queries/runMetadata';

// Copy button component
const CopyButton = ({ value }: { value: string }) => {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    const success = await copyToClipboard(value);
    if (success) {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    }
  };

  return (
    <Button
      type="button"
      variant="ghost"
      size="sm"
      onClick={handleCopy}
      className="gap-1.5"
    >
      {copied ? (
        <>
          <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
          </svg>
          Copied!
        </>
      ) : (
        <>
          <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z" />
          </svg>
          Copy
        </>
      )}
    </Button>
  );
};

// Status badge helper
const renderStatusBadge = (status: RunStatus) => {
  const statusLabel: Record<RunStatus, string> = {
    [RunStatus.NOT_RUN]: 'Not run',
    [RunStatus.RUNNING]: 'Running',
    [RunStatus.PASSED]: 'Passed',
    [RunStatus.FAILED]: 'Failed',
    [RunStatus.CANCELLED]: 'Cancelled',
  };
  
  const map: Record<RunStatus, 'success' | 'error' | 'warning' | 'info' | 'neutral'> = {
    [RunStatus.NOT_RUN]: 'neutral',
    [RunStatus.RUNNING]: 'info',
    [RunStatus.PASSED]: 'success',
    [RunStatus.FAILED]: 'error',
    [RunStatus.CANCELLED]: 'warning',
  };
  
  return <Badge variant={map[status] ?? 'neutral'}>{statusLabel[status]}</Badge>;
};

type FullLogState = 'loading' | 'available' | 'missing' | 'denied' | 'unavailable';

export function classifyFullLogDocument(
  contentType: string,
  bodyText: string,
): Exclude<FullLogState, 'loading'> {
  if (contentType.toLowerCase().startsWith('text/html')) return 'available';
  if (bodyText.length > 4096) return 'unavailable';
  if (contentType.toLowerCase().startsWith('text/plain') &&
      bodyText.trim() === 'Invalid or missing API Key') return 'denied';
  if (!contentType.toLowerCase().includes('json')) return 'unavailable';
  try {
    const value: unknown = JSON.parse(bodyText);
    const detail =
      typeof value === 'object' && value !== null && 'detail' in value &&
      typeof value.detail === 'string'
        ? value.detail.toLowerCase()
        : '';
    if (detail.includes('log.html not available') || detail.includes('unknown run id'))
      return 'missing';
    if (detail.includes('not authenticated') || detail.includes('invalid authentication') || detail.includes('forbidden'))
      return 'denied';
  } catch {
    return 'unavailable';
  }
  return 'unavailable';
}

const apiErrorStatus = (error: unknown) =>
  error instanceof RuntimeApiError ? error.status : 0;

const runErrorMessage = (error: unknown) => {
  const status = apiErrorStatus(error);
  if (status === 404) return 'Run not found or no longer available.';
  if (status === 401 || status === 403) return 'Access denied for this Run.';
  return 'Run details are unavailable. Check the Runtime connection and retry.';
};

const consoleErrorMessage = (error: unknown) => {
  const status = apiErrorStatus(error);
  if (status === 404) return 'Console output is not available for this Run.';
  if (status === 401 || status === 403) return 'Console output is not authorized.';
  if (status === 0) return 'Runtime connection lost. Reconnecting; the last received snapshot is preserved when available.';
  return 'Console output is temporarily unavailable.';
};

const emptyConsoleMessage = (status: RunStatus) => {
  if (status === RunStatus.NOT_RUN) return 'Run has not started; no console output yet.';
  if (status === RunStatus.RUNNING) return 'Run is active; no console output has been captured yet.';
  if (status === RunStatus.PASSED) return 'Run completed with no console output.';
  if (status === RunStatus.FAILED) return 'Run failed with no console output.';
  if (status === RunStatus.CANCELLED) return 'Run was cancelled with no console output.';
  return 'No console output was recorded.';
};

export const LogsPage = () => {
  const { runId } = useParams<{ runId: string }>();
  return <RunLogs key={runId} runId={runId} />;
};

const ScheduleLink = ({ runId }: { runId: string }) => {
  const origin = useQuery({
    queryKey: ['run-schedule-execution', runId],
    queryFn: ({ signal }) => getRunScheduleExecution(runId, signal),
    retry: false,
  });
  const link = origin.data;
  const status = origin.error instanceof RuntimeApiError ? origin.error.status : undefined;
  return (
    <section className="min-w-0 break-words lg:col-span-2">
      <h3 className="mb-2 text-sm font-semibold text-muted-foreground">Schedule provenance</h3>
      {origin.isPending ? (
        <p>Checking for a Schedule execution…</p>
      ) : status === 401 || status === 403 ? (
        <p>Access to Schedule provenance denied.</p>
      ) : status === 404 ? (
        <p>Schedule provenance is unavailable for this Run or Runtime.</p>
      ) : origin.isError ? (
        <>
          <p role="status">Schedule lookup failed.</p>
          <Button variant="ghost" disabled={origin.isFetching} onClick={() => void origin.refetch()}>
            Retry Schedule lookup
          </Button>
        </>
      ) : link?.state === 'linked' ? (
        <>
          <p>Schedule: {link.schedule_id}</p>
          <p>Schedule execution: {link.execution_id}</p>
          <Link className="focus-ring underline" to={`/schedules?search=${encodeURIComponent(link.schedule_id)}`}>View schedule</Link>
        </>
      ) : link?.state === 'none' ? (
        <p>No linked Schedule execution found.</p>
      ) : link?.state === 'ambiguous' ? (
        <p>Schedule provenance is ambiguous.</p>
      ) : (
        <p>Schedule provenance is unavailable on this Runtime.</p>
      )}
    </section>
  );
};

const RunLogs = ({ runId }: { runId: string | undefined }) => {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const runQuery = useRunMetadata(runId ?? '');
  const [cancelError, setCancelError] = useState<string | null>(null);
  const cancelMutation = useMutation({
    mutationFn: (id: string) => cancelRuntimeRun(id),
    onSuccess: async () => {
      setCancelError(null);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: runtimeQueryKeys.runs() }),
        runId ? queryClient.invalidateQueries({ queryKey: runtimeQueryKeys.run(runId) }) : Promise.resolve(),
      ]);
      void runQuery.refetch();
    },
    onError: (err) => {
      setCancelError(err instanceof Error ? `Unable to cancel run: ${err.message}` : 'Unable to cancel run.');
    },
  });
  const [inspectedRunId, setInspectedRunId] = useState<string | null>(null);
  const detailQuery = useQuery({
    queryKey: runtimeQueryKeys.run(runId ?? ''),
    queryFn: ({ signal }) => getRuntimeRun(runId!, signal),
    enabled: Boolean(runId && inspectedRunId === runId),
  });
  const [activeTab, setActiveTab] = useState<'console' | 'fullLog'>('console');
  const [fullLogState, setFullLogState] = useState<FullLogState>('loading');
  const [fullLogAttempt, setFullLogAttempt] = useState(0);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [wrap, setWrap] = useState(true);
  const [follow, setFollow] = useState(true);
  const consoleRef = useRef<HTMLDivElement>(null);
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const run = runQuery.data;
  const active = run?.status === RunStatus.RUNNING || run?.status === RunStatus.NOT_RUN;
  const consoleQuery = useQuery({
    queryKey: ['run-console', runId],
    queryFn: ({ signal }) => getRuntimeConsole(runId!, signal),
    enabled: Boolean(runId && run),
    refetchInterval: (query) =>
      follow &&
      active &&
      ![401, 403, 404].includes(apiErrorStatus(query.state.error))
        ? 5000
        : false,
  });
  const refetchConsole = consoleQuery.refetch;
  const runStatus = run?.status;
  const previousStatus = useRef(runStatus);
  useEffect(() => {
    const wasActive = previousStatus.current === RunStatus.RUNNING || previousStatus.current === RunStatus.NOT_RUN;
    const isTerminal = runStatus === RunStatus.PASSED || runStatus === RunStatus.FAILED || runStatus === RunStatus.CANCELLED;
    if (wasActive && isTerminal) void refetchConsole();
    previousStatus.current = runStatus;
  }, [runStatus, refetchConsole]);
  useEffect(() => {
    if (follow && activeTab === 'console' && consoleRef.current) consoleRef.current.scrollTop = consoleRef.current.scrollHeight;
  }, [follow, activeTab, consoleQuery.data]);

  useEffect(() => {
    if (activeTab !== 'fullLog' || fullLogState !== 'loading') return;
    const timer = window.setTimeout(() => {
      setFullLogState((current) => current === 'loading' ? 'unavailable' : current);
    }, 10000);
    return () => window.clearTimeout(timer);
  }, [activeTab, fullLogState, fullLogAttempt]);

  if (!runId) {
    return (
      <div className="flex h-full items-center justify-center text-base text-muted-foreground">
        Select a run from the history to inspect logs.
      </div>
    );
  }

  if (runQuery.isPending) {
    return (
      <div className="flex h-full items-center justify-center">
        <Loading text="Loading run details..." />
      </div>
    );
  }

  if (!run) {
    return (
      <div className="flex h-full items-center justify-center">
        <div className="max-w-md rounded-lg p-8 text-center">
          <ErrorBanner message={runErrorMessage(runQuery.error)} />
          {runQuery.error && (
            <Button variant="ghost" onClick={() => void runQuery.refetch()}>Retry</Button>
          )}
          <div className="mt-6">
            <Button variant="secondary" size="lg" onClick={() => navigate('/runs')}>
              Back to run history
            </Button>
          </div>
        </div>
      </div>
    );
  }

  const consoleStatus = apiErrorStatus(consoleQuery.error);
  const preserveConsoleSnapshot = Boolean(
    consoleQuery.error && consoleQuery.data && ![401, 403, 404].includes(consoleStatus),
  );
  const logContent =
    consoleQuery.error && !preserveConsoleSnapshot
      ? ''
      : consoleQuery.data?.text ?? '';
  const refresh = () => {
    void consoleQuery.refetch();
    void runQuery.refetch();
  };

  const logHtmlUrl = `${baseUrl}/api/runs/${encodeURIComponent(runId)}/log.html`;
  const selectTab = (tab: 'console' | 'fullLog', index: number) => {
    if (tab === 'fullLog' && activeTab !== tab) setFullLogState('loading');
    setActiveTab(tab);
    tabRefs.current[index]?.focus();
  };
  const onTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    let next = index;
    if (event.key === 'ArrowRight') next = (index + 1) % 2;
    else if (event.key === 'ArrowLeft') next = (index + 1) % 2;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = 1;
    else return;
    event.preventDefault();
    selectTab(next === 0 ? 'console' : 'fullLog', next);
  };
  const inspectFullLogFrame = () => {
    const document = iframeRef.current?.contentDocument;
    const contentType = document?.contentType ?? '';
    // Avoid reading HTML execution logs just to classify an error response.
    const body = document?.body;
    const text = contentType.startsWith('text/html')
      ? ''
      : (body?.querySelector('pre') ?? body)?.firstChild?.nodeValue ?? '';
    setFullLogState(classifyFullLogDocument(contentType, text));
  };
  const retryFullLog = () => {
    setFullLogState('loading');
    setFullLogAttempt((attempt) => attempt + 1);
  };

  const runStatusError = apiErrorStatus(runQuery.error);
  if (runQuery.error && [401, 403, 404].includes(runStatusError)) {
    return (
      <div className="flex h-full items-center justify-center">
        <div className="max-w-md rounded-lg p-8 text-center">
          <ErrorBanner message={runErrorMessage(runQuery.error)} />
          <Button className="mt-6" variant="secondary" onClick={() => navigate('/runs')}>
            Back to run history
          </Button>
        </div>
      </div>
    );
  }

  return (
    <div className="h-full flex flex-col p-8 space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-foreground">Run Details</h1>
          <p className="mt-1 text-base text-muted-foreground">
            Inspect the execution output and detailed logs.
          </p>
        </div>
        <div className="flex items-center gap-3">
          {active && (
            <Button
              variant="outline"
              disabled={cancelMutation.isPending}
              onClick={() => {
                setCancelError(null);
                cancelMutation.mutate(runId);
              }}
            >
              {cancelMutation.isPending ? 'Cancelling…' : 'Cancel run'}
            </Button>
          )}
          <Button variant="ghost" asChild>
            <Link to={`/artifacts/${encodeURIComponent(runId)}`}>
              Artifacts
            </Link>
          </Button>
          <Button variant="ghost" onClick={() => navigate('/runs')}>
            Back to run history
          </Button>
        </div>
      </div>

      {cancelError && <ErrorBanner message={cancelError} />}

      {/* Run Info Card */}
      <div className="rounded-xl border border-border bg-card shadow-sm p-5">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-4">
            <div>
              <h2 className="text-xl font-semibold text-card-foreground">Run #{run.numbered_id}</h2>
              <p className="text-base text-muted-foreground mt-1">
                {new Date(run.start_time).toLocaleString()}
              </p>
            </div>
            {renderStatusBadge(run.status)}
          </div>
          <div className="text-sm text-muted-foreground font-mono">
            {run.id}
          </div>
        </div>
      </div>

      <details open={Boolean(runId && inspectedRunId === runId)} onToggle={(event) => setInspectedRunId(event.currentTarget.open ? runId : null)} className="rounded-xl border border-border bg-card p-5 shadow-sm">
        <summary className="cursor-pointer font-medium text-card-foreground">
          Show run inputs and result
        </summary>
        {detailQuery.isFetching ? <p>Loading run inputs and result...</p> : detailQuery.error ? <div><ErrorBanner message={runErrorMessage(detailQuery.error)} /><Button variant="ghost" onClick={() => void detailQuery.refetch()}>Retry</Button></div> : detailQuery.data ? <div className="mt-4 grid gap-5 lg:grid-cols-2">
          {runId && <ScheduleLink runId={runId} />}
          <section className="min-w-0">
            <h3 className="mb-2 text-sm font-semibold text-muted-foreground">
              Inputs
            </h3>
            <pre className="max-h-96 overflow-auto rounded-md bg-muted/40 p-3 text-xs text-foreground">
              {detailQuery.data.inputs || 'No inputs recorded.'}
            </pre>
          </section>
          <section className="min-w-0">
            <h3 className="mb-2 text-sm font-semibold text-muted-foreground">
              Result
            </h3>
            <pre className="max-h-96 overflow-auto rounded-md bg-muted/40 p-3 text-xs text-foreground">
              {detailQuery.data.result ?? detailQuery.data.error_message ?? 'No result recorded.'}
            </pre>
          </section>
        </div> : null}
      </details>

      {runQuery.error && (
        <div>
          <ErrorBanner message="Run status could not be refreshed. The last known status is shown." />
          <Button variant="ghost" onClick={() => void runQuery.refetch()}>Retry status</Button>
        </div>
      )}

      {/* Tabs */}
      <div role="tablist" aria-label="Run output" className="flex items-center gap-1 border-b border-border">
        <button
          ref={(element) => { tabRefs.current[0] = element; }}
          type="button"
          role="tab"
          id="console-tab"
          aria-controls="console-panel"
          aria-selected={activeTab === 'console'}
          tabIndex={activeTab === 'console' ? 0 : -1}
          onClick={() => selectTab('console', 0)}
          onKeyDown={(event) => onTabKeyDown(event, 0)}
          className={cn(
            'px-4 py-3 text-base font-medium transition-colors duration-150',
            'border-b-2 -mb-px',
            activeTab === 'console'
              ? 'border-primary text-primary'
              : 'border-transparent text-muted-foreground hover:text-foreground hover:border-border',
          )}
        >
          Console Output
        </button>
        <button
          ref={(element) => { tabRefs.current[1] = element; }}
          type="button"
          role="tab"
          id="full-log-tab"
          aria-controls="full-log-panel"
          aria-selected={activeTab === 'fullLog'}
          tabIndex={activeTab === 'fullLog' ? 0 : -1}
          onClick={() => selectTab('fullLog', 1)}
          onKeyDown={(event) => onTabKeyDown(event, 1)}
          className={cn(
            'px-4 py-3 text-base font-medium transition-colors duration-150',
            'border-b-2 -mb-px',
            activeTab === 'fullLog'
              ? 'border-primary text-primary'
              : 'border-transparent text-muted-foreground hover:text-foreground hover:border-border',
          )}
        >
          Full Log (HTML)
        </button>
      </div>

      {/* Content Area */}
      <div className="flex-1 min-h-0">
        <div
          id="console-panel"
          role="tabpanel"
          aria-labelledby="console-tab"
          tabIndex={0}
          hidden={activeTab !== 'console'}
          style={activeTab === 'console' ? undefined : { display: 'none' }}
          className="h-full rounded-xl border border-border bg-card shadow-sm flex flex-col"
        >
          <div className="flex items-center justify-between border-b border-border px-5 py-3">
            <span className="text-sm font-medium text-muted-foreground uppercase tracking-wide">
              Console Output
            </span>
            <div className="flex flex-wrap items-center gap-2">
              <span role="status">
                {consoleQuery.error
                  ? consoleStatus === 0
                    ? 'Reconnecting to Runtime…'
                    : 'Console snapshot unavailable'
                  : follow && active
                    ? 'Following every 5 seconds'
                    : 'Console snapshot'}
              </span>
              {active && (
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    if (!follow) refresh();
                    setFollow(!follow);
                  }}
                >
                  {follow ? 'Pause following' : 'Resume following'}
                </Button>
              )}
              <Button variant="ghost" size="sm" onClick={refresh}>Refresh</Button>
              <Button variant="ghost" size="sm" onClick={() => setWrap(!wrap)}>{wrap ? 'Disable wrap' : 'Enable wrap'}</Button>
              <CopyButton value={logContent} />
            </div>
          </div>
          <div ref={consoleRef} className="flex-1 overflow-auto p-5">
            {consoleQuery.isPending && !consoleQuery.data ? (
              <div>Loading console snapshot...</div>
            ) : (
              <>
                {consoleQuery.error && (
                  <div className="mb-3">
                    <ErrorBanner message={consoleErrorMessage(consoleQuery.error)} />
                    {preserveConsoleSnapshot && (
                      <p role="status">Showing the last successful console snapshot.</p>
                    )}
                    <Button variant="ghost" size="sm" onClick={() => void consoleQuery.refetch()}>
                      Retry console
                    </Button>
                  </div>
                )}
                {(!consoleQuery.error || preserveConsoleSnapshot) && consoleQuery.data?.truncated && (
                  <p>Showing the last 256 KiB; earlier output is omitted. <Link className="underline" to={`/artifacts/${encodeURIComponent(runId)}`}>Open artifacts</Link> to download the complete output.</p>
                )}
                {logContent ? (
                  <pre className={cn('font-mono text-sm', wrap ? 'whitespace-pre-wrap break-words' : 'whitespace-pre')}>{logContent}</pre>
                ) : !consoleQuery.error || preserveConsoleSnapshot ? (
                  <p>{emptyConsoleMessage(run.status)}</p>
                ) : null}
              </>
            )}
          </div>
        </div>

        <div
          id="full-log-panel"
          role="tabpanel"
          aria-labelledby="full-log-tab"
          tabIndex={0}
          hidden={activeTab !== 'fullLog'}
          style={activeTab === 'fullLog' ? undefined : { display: 'none' }}
          className="h-full rounded-xl border border-border bg-card shadow-sm overflow-hidden flex flex-col"
        >
          {activeTab === 'fullLog' && (
            <>
              <div className="flex items-center justify-between border-b border-border px-5 py-3">
                <span className="text-sm font-medium text-muted-foreground uppercase tracking-wide">
                  Full Execution Log
                </span>
                <Button
                  variant="ghost"
                  size="sm"
                  disabled={fullLogState !== 'available'}
                  onClick={() => window.open(logHtmlUrl, '_blank')}
                  className="gap-1.5"
                >
                  <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                    <path strokeLinecap="round" strokeLinejoin="round" d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14" />
                  </svg>
                  Open in new tab
                </Button>
              </div>
              {fullLogState === 'loading' && <p role="status" className="p-3">Loading full HTML log…</p>}
              {fullLogState === 'available' && <p role="status" className="p-3">Full HTML log loaded.</p>}
              {fullLogState === 'missing' && <div role="alert" className="p-3">Full HTML log is not available for this Run.<Button variant="ghost" size="sm" onClick={retryFullLog}>Retry</Button></div>}
              {fullLogState === 'denied' && <div role="alert" className="p-3">Full HTML log access is not authorized.<Button variant="ghost" size="sm" onClick={retryFullLog}>Retry</Button></div>}
              {fullLogState === 'unavailable' && <div role="alert" className="p-3">Full HTML log could not be loaded. Check the Runtime connection and retry.<Button variant="ghost" size="sm" onClick={retryFullLog}>Retry</Button></div>}
              <div className="flex-1 bg-white dark:bg-gray-900 rounded-b-xl overflow-hidden">
                <iframe
                  key={`${runId}:${fullLogAttempt}`}
                  ref={iframeRef}
                  src={logHtmlUrl}
                  onLoad={inspectFullLogFrame}
                  onError={() => setFullLogState('unavailable')}
                  className={cn('w-full h-full border-0', fullLogState !== 'available' && 'hidden')}
                  title="Run Log"
                />
              </div>
            </>
          )}
        </div>
      </div>

    </div>
  );
};
