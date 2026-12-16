import { useEffect, useState, useRef } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useNavigate, useParams } from 'react-router-dom';

import { Button } from '@/core/components/ui/Button';
import { Loading } from '@/core/components/ui/Loading';
import { ErrorBanner } from '@/core/components/ui/ErrorBanner';
import { baseUrl } from '@/shared/api-client';
import { getRuntimeConsole, getRuntimeRun } from '@/shared/runtime-api';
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

export const LogsPage = () => {
  const { runId } = useParams<{ runId: string }>();
  return <RunLogs key={runId} runId={runId} />;
};

const RunLogs = ({ runId }: { runId: string | undefined }) => {
  const navigate = useNavigate();
  const runQuery = useRunMetadata(runId ?? '');
  const [inspectedRunId, setInspectedRunId] = useState<string | null>(null);
  const detailQuery = useQuery({
    queryKey: runtimeQueryKeys.run(runId ?? ''),
    queryFn: ({ signal }) => getRuntimeRun(runId!, signal),
    enabled: Boolean(runId && inspectedRunId === runId),
  });
  const [activeTab, setActiveTab] = useState<'console' | 'fullLog'>('console');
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
    refetchInterval: follow && active ? 5000 : false,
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
          <ErrorBanner
            message={runQuery.error?.message ?? `Run ${runId} was not found.`}
          />
          <div className="mt-6">
            <Button variant="secondary" size="lg" onClick={() => navigate('/runs')}>
              Back to run history
            </Button>
          </div>
        </div>
      </div>
    );
  }

  const logContent = consoleQuery.error ? '' : consoleQuery.data?.text ?? '';
  const refresh = () => {
    void consoleQuery.refetch();
    void runQuery.refetch();
  };

  const logHtmlUrl = `${baseUrl}/api/runs/${encodeURIComponent(runId)}/log.html`;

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
          <Button variant="ghost" onClick={() => navigate('/runs')}>
            Back to run history
          </Button>
        </div>
      </div>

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
        {detailQuery.isFetching ? <p>Loading run inputs and result...</p> : detailQuery.error ? <div><ErrorBanner message={`Unable to load run details: ${detailQuery.error.message}`} /><Button variant="ghost" onClick={() => void detailQuery.refetch()}>Retry</Button></div> : detailQuery.data ? <div className="mt-4 grid gap-5 lg:grid-cols-2">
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
      <div className="flex items-center gap-1 border-b border-border">
        <button
          onClick={() => setActiveTab('console')}
          className={cn(
            'px-4 py-3 text-base font-medium transition-colors duration-150',
            'border-b-2 -mb-px',
            activeTab === 'console'
              ? 'border-primary text-primary'
              : 'border-transparent text-muted-foreground hover:text-foreground hover:border-border'
          )}
        >
          Console Output
        </button>
        <button
          onClick={() => setActiveTab('fullLog')}
          className={cn(
            'px-4 py-3 text-base font-medium transition-colors duration-150',
            'border-b-2 -mb-px',
            activeTab === 'fullLog'
              ? 'border-primary text-primary'
              : 'border-transparent text-muted-foreground hover:text-foreground hover:border-border'
          )}
        >
          Full Log (HTML)
        </button>
      </div>

      {/* Content Area */}
      <div className="flex-1 min-h-0">
        {activeTab === 'console' ? (
          <div className="h-full rounded-xl border border-border bg-card shadow-sm flex flex-col">
            <div className="flex items-center justify-between border-b border-border px-5 py-3">
              <span className="text-sm font-medium text-muted-foreground uppercase tracking-wide">
                Console Output
              </span>
              <div className="flex flex-wrap items-center gap-2">
                <span role="status">{follow && active ? 'Following every 5 seconds' : 'Console snapshot'}</span>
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
              {consoleQuery.isPending ? (
                <div>Loading console snapshot...</div>
              ) : consoleQuery.error ? (
                <ErrorBanner message={`Console output unavailable: ${consoleQuery.error.message}`} />
              ) : (
                <>
                  {consoleQuery.data?.truncated && <p>Showing the last 256 KiB; earlier output is omitted. <a className="underline" href={`/artifacts/${encodeURIComponent(runId)}`}>Open artifacts</a> to download the complete output.</p>}
                  <pre className={cn('font-mono text-sm', wrap ? 'whitespace-pre-wrap break-words' : 'whitespace-pre')}>{logContent || 'Console output is empty.'}</pre>
                </>
              )}
            </div>
          </div>
        ) : (
          <div className="h-full rounded-xl border border-border bg-card shadow-sm overflow-hidden flex flex-col">
            <div className="flex items-center justify-between border-b border-border px-5 py-3">
              <span className="text-sm font-medium text-muted-foreground uppercase tracking-wide">
                Full Execution Log
              </span>
              <Button
                variant="ghost"
                size="sm"
                onClick={() => window.open(logHtmlUrl, '_blank')}
                className="gap-1.5"
              >
                <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14" />
                </svg>
                Open in new tab
              </Button>
            </div>
            <div className="flex-1 bg-white dark:bg-gray-900 rounded-b-xl overflow-hidden">
              <iframe
                ref={iframeRef}
                src={logHtmlUrl}
                className="w-full h-full border-0"
                title="Run Log"
              />
            </div>
          </div>
        )}
      </div>
    </div>
  );
};
