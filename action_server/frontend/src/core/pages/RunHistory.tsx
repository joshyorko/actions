import { useMemo, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';

import { Button } from '@/core/components/ui/Button';
import { Input } from '@/core/components/ui/Input';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/core/components/ui/Table';
import { Badge } from '@/core/components/ui/Badge';
import { Loading } from '@/core/components/ui/Loading';
import { ErrorBanner } from '@/core/components/ui/ErrorBanner';
import { DropdownMenu, DropdownMenuTrigger, DropdownMenuContent, DropdownMenuItem } from '@/core/components/ui/DropdownMenu';
import { Select, SelectItem } from '@/core/components/ui/Select';
import { useActionServerContext } from '@/shared/context/actionServerContext';
import { useCancelRuntimeRun, useRuntimeRunPages, useRuntimeWebsocketStatus } from '@/queries/runtime';
import { RunSummary, RunStatus } from '@/shared/types';
import { cn } from '@/shared/utils/cn';
import { baseUrl } from '@/shared/api-client';
import { runtimeQueryKeys } from '@/shared/runtime-query-keys';

// Status styles are now handled by Badge component variants

const statusLabel: Record<RunStatus, string> = {
  [RunStatus.NOT_RUN]: 'Not run',
  [RunStatus.RUNNING]: 'Running',
  [RunStatus.PASSED]: 'Passed',
  [RunStatus.FAILED]: 'Failed',
  [RunStatus.CANCELLED]: 'Cancelled',
};

const formatDuration = (run: RunSummary) => {
  if (run.run_time == null || !Number.isFinite(run.run_time) || run.run_time < 0) {
    return '—';
  }
  if (run.run_time < 1) {
    return `${Math.round(run.run_time * 1000)} ms`;
  }
  return `${run.run_time.toFixed(2)} s`;
};

// Icon components for run types
const ActionIcon = () => (
  <svg className="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
    <path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z" />
  </svg>
);

const RobotIcon = () => (
  <svg className="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
    <rect x="3" y="11" width="18" height="10" rx="2" />
    <circle cx="12" cy="5" r="2" />
    <path d="M12 7v4" />
    <line x1="8" y1="16" x2="8" y2="16" />
    <line x1="16" y1="16" x2="16" y2="16" />
  </svg>
);

export const RunHistoryPage = () => {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { loadedActions } = useActionServerContext();
  const queryClient = useQueryClient();
  const typeFilter = searchParams.get('type') || 'all';
  const setTypeFilter = (value: string) => {
    const next = new URLSearchParams(searchParams);
    if (value === 'all') next.delete('type');
    else next.set('type', value);
    setSearchParams(next, { replace: true });
  };
  const [isRefreshing, setIsRefreshing] = useState(false);
  const currentSearch = searchParams.get('search') || '';
  const day = searchParams.get('day') || '';
  const status = searchParams.get('status') || 'all';
  const action = searchParams.get('action') || '';
  const packageName = searchParams.get('package') || '';
  const setFilter = (key: string, value: string) => {
    const next = new URLSearchParams(searchParams);
    if (!value || value === 'all') next.delete(key);
    else next.set(key, value);
    setSearchParams(next, { replace: true });
  };
  const runsQuery = useRuntimeRunPages(typeFilter, { search: currentSearch, day, status, action, package: packageName });
  const websocketStatus = useRuntimeWebsocketStatus();
  const cancelRun = useCancelRuntimeRun();
  const [cancelError, setCancelError] = useState<string | null>(null);
  const allRuns = runsQuery.data?.pages.flat() ?? [];

  const handleRefresh = async () => {
    setIsRefreshing(true);
    try {
      await queryClient.invalidateQueries({ queryKey: runtimeQueryKeys.runs() });
    } finally {
      // Short delay to show feedback
      setTimeout(() => setIsRefreshing(false), 300);
    }
  };

  const actionLookup = useMemo(() => {
    const map = new Map<string, string>();
    loadedActions.data?.forEach((pkg) => {
      pkg.actions.forEach((action) => {
        map.set(action.id, `${pkg.name} / ${action.name}`);
      });
    });
    return map;
  }, [loadedActions.data]);

  // Get run name/label based on type
  const getRunLabel = (run: RunSummary) => {
    const runType = run.run_type || 'action';
    if (runType === 'robot') {
      return run.robot_task_name || 'Unknown Task';
    }
    return actionLookup.get(run.action_id) || run.action_id;
  };

  // Get run subtitle based on type
  const getRunSubtitle = (run: RunSummary) => {
    const runType = run.run_type || 'action';
    if (runType === 'robot') {
      return run.robot_package_path || '';
    }
    return run.id;
  };

  const handleViewDetails = (run: RunSummary) => {
    navigate(`/logs/${run.id}`);
  };

  const handleDownloadLogs = (run: RunSummary) => {
    // Create a temporary anchor element to trigger the download
    const link = document.createElement('a');
    link.href = `${baseUrl}/api/runs/${run.id}/log.html`;
    link.download = `run-${run.numbered_id}-log.html`;
    link.target = '_blank';
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  };

  const isUnfiltered = !currentSearch && !day && status === 'all' && !action && !packageName && typeFilter === 'all';

  return (
    <div className="h-full space-y-6 p-6 animate-fadeInUp">
      {websocketStatus.data.phase === 'reconnecting' ? (
        <p role="status" className="rounded-md border border-border p-3 text-sm text-muted-foreground">
          Live run updates are reconnecting (attempt {websocketStatus.data.attempt} of {websocketStatus.data.maxAttempts}).
        </p>
      ) : websocketStatus.data.phase === 'offline' ? (
        <div role="status" className="rounded-md border border-border p-3 text-sm text-muted-foreground">
          Live run updates are offline after {websocketStatus.data.maxAttempts} attempts. Refresh runs to check for changes.
        </div>
      ) : null}
      <div className="rounded-lg border border-border bg-card shadow-sm">
        <div className="flex flex-col gap-4 border-b border-border p-6 sm:flex-row sm:items-center sm:justify-between">
          <div className="space-y-1">
            <h1 className="text-2xl font-semibold text-card-foreground">Run History</h1>
            <p className="text-sm text-muted-foreground">
              Monitor executions across all Actions and Robots. Filter by type, name, or run identifier.
            </p>
          </div>
          <div className="flex w-full gap-2 sm:w-auto">
            <Input
              value={currentSearch}
              maxLength={200}
              placeholder="Filter by name or run id"
              className="transition-all duration-200 focus:scale-[1.02] motion-reduce:focus:scale-100"
              onChange={(event) => setFilter('search', event.target.value)}
            />
            <Select 
              value={typeFilter} 
              onValueChange={setTypeFilter} 
              className={cn(
                "w-[150px]",
                typeFilter === 'action' && "border-primary/50 ring-1 ring-primary/20",
                typeFilter === 'robot' && "border-info/50 ring-1 ring-info/20"
              )}
            >
              <SelectItem value="all">All Types</SelectItem>
              <SelectItem value="action">Actions Only</SelectItem>
              <SelectItem value="robot">Robots Only</SelectItem>
            </Select>
            <Input aria-label="UTC day" type="date" value={day} onChange={(event) => setFilter('day', event.target.value)} />
            <select aria-label="Status" value={status} onChange={(event) => setFilter('status', event.target.value)}>
              <option value="all">All statuses</option><option value="not_run">Not run</option><option value="running">Running</option><option value="passed">Passed</option><option value="failed">Failed</option><option value="cancelled">Cancelled</option>
            </select>
            {(action || packageName) && <span>Action: {packageName} / {action}</span>}
            <Button variant="ghost" onClick={() => {
              setSearchParams({});
            }}>
              Reset
            </Button>
            <Button 
              variant="ghost" 
              onClick={handleRefresh}
              disabled={isRefreshing}
              title="Refresh runs"
            >
              <svg 
                className={cn("h-4 w-4", isRefreshing && "animate-spin")} 
                fill="none" 
                viewBox="0 0 24 24" 
                stroke="currentColor" 
                strokeWidth="2"
              >
                <path strokeLinecap="round" strokeLinejoin="round" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
              </svg>
            </Button>
          </div>
        </div>

        <div className="p-6">
          {cancelError && (
            <div className="mb-4">
              <ErrorBanner message={cancelError} />
            </div>
          )}
          {runsQuery.isPending && <Loading text="Loading run history…" />}
          {runsQuery.error && <ErrorBanner message={`Unable to load run history: ${runsQuery.error.message}`} />}
          {!runsQuery.isPending && !runsQuery.error && allRuns.length === 0 && (
            <div role="status" className="mb-4">
              {isUnfiltered ? (
                <>
                  <p>No runs recorded yet</p>
                  <Button variant="ghost" onClick={() => navigate('/actions')}>Go to actions</Button>
                </>
              ) : <p>No runs match these filters.</p>}
            </div>
          )}
          <div className="rounded-md border border-border">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="w-20">Run #</TableHead>
                  <TableHead className="w-24">Type</TableHead>
                  <TableHead>Name</TableHead>
                  <TableHead>Started</TableHead>
                  <TableHead className="hidden sm:table-cell">Duration</TableHead>
                  <TableHead>Status</TableHead>
                  <TableHead className="w-20 text-right">Actions</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {allRuns.map((run, index) => {
                  const runType = run.run_type || 'action';
                  const label = getRunLabel(run);
                  const subtitle = getRunSubtitle(run);
                  return (
                    <TableRow
                      key={run.id}
                      className={cn(
                        'hover:bg-muted/50 transition-all duration-200 cursor-pointer',
                        'animate-fadeInUp',
                        'motion-reduce:animate-none',
                        'relative'
                      )}
                      style={{ animationDelay: `${index * 30}ms` }}
                      onClick={() => handleViewDetails(run)}
                    >
                      <TableCell className="font-mono text-sm text-foreground">
                        <div className="flex items-center gap-2">
                          <span 
                            className={cn(
                              "w-1 h-6 rounded-full shrink-0",
                              runType === 'robot' ? 'bg-info' : 'bg-primary'
                            )}
                            aria-hidden="true"
                          />
                          {run.numbered_id}
                        </div>
                      </TableCell>
                      <TableCell>
                        <Badge 
                          variant={runType === 'robot' ? 'secondary' : 'primary'}
                          className="gap-1.5"
                        >
                          {runType === 'robot' ? <RobotIcon /> : <ActionIcon />}
                          {runType === 'robot' ? 'Robot' : 'Action'}
                        </Badge>
                      </TableCell>
                      <TableCell>
                        <div className="flex flex-col gap-0.5">
                          <span className="font-medium text-card-foreground">{label}</span>
                          <span className="text-xs text-muted-foreground truncate max-w-[300px]">
                            {runType === 'robot' ? (
                              <span className="flex items-center gap-1">
                                <span className="text-info/70">Package:</span>
                                <span className="font-mono">{subtitle || '—'}</span>
                              </span>
                            ) : (
                              <span className="flex items-center gap-1">
                                <span className="text-primary/70">Run ID:</span>
                                <span className="font-mono">{subtitle}</span>
                              </span>
                            )}
                          </span>
                        </div>
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-sm text-muted-foreground">
                        {new Date(run.start_time).toLocaleString()}
                      </TableCell>
                      <TableCell className="hidden whitespace-nowrap text-sm text-muted-foreground sm:table-cell">
                        <span className="inline-flex items-center gap-1.5">
                          {formatDuration(run)}
                        </span>
                      </TableCell>
                      <TableCell>
                        <Badge variant={
                          run.status === RunStatus.PASSED ? 'success' :
                          run.status === RunStatus.FAILED ? 'error' :
                          run.status === RunStatus.RUNNING ? 'info' :
                          run.status === RunStatus.CANCELLED ? 'warning' : 'neutral'
                        }>
                          {statusLabel[run.status] ?? 'Unknown'}
                        </Badge>
                      </TableCell>
                      <TableCell className="text-right">
                        <div className="flex items-center justify-end gap-1">
                          {(run.status === RunStatus.RUNNING || run.status === RunStatus.NOT_RUN) && (
                            <Button
                              variant="ghost"
                              size="sm"
                              disabled={cancelRun.isPending}
                              onClick={(e) => {
                                e.stopPropagation();
                                setCancelError(null);
                                cancelRun.mutate(
                                  { runId: run.id },
                                  {
                                    onError: (err) => {
                                      setCancelError(
                                        err instanceof Error
                                          ? `Unable to cancel run #${run.numbered_id}: ${err.message}`
                                          : `Unable to cancel run #${run.numbered_id}.`,
                                      );
                                    },
                                  },
                                );
                              }}
                              aria-label={`Cancel run ${run.numbered_id}`}
                            >
                              Cancel
                            </Button>
                          )}
                          <Button variant="ghost" size="sm" asChild>
                            <Link
                              to={`/artifacts/${encodeURIComponent(run.id)}`}
                              onClick={(e) => e.stopPropagation()}
                              aria-label={`Artifacts for run ${run.numbered_id}`}
                            >
                              Artifacts
                            </Link>
                          </Button>
                          <Button variant="ghost" size="sm" onClick={(e) => { e.stopPropagation(); handleViewDetails(run); }} aria-label={`Inspect run ${run.numbered_id}`}>Inspect</Button>
                          <DropdownMenu>
                            <DropdownMenuTrigger asChild>
                              <Button
                                variant="ghost"
                                size="icon"
                                aria-label={`More actions for run ${run.numbered_id}`}
                                onClick={(e) => e.stopPropagation()}
                              >
                                <svg className="h-4 w-4" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
                                  <circle cx="5" cy="12" r="2" />
                                  <circle cx="12" cy="12" r="2" />
                                  <circle cx="19" cy="12" r="2" />
                                </svg>
                              </Button>
                            </DropdownMenuTrigger>
                            <DropdownMenuContent align="end">
                              <DropdownMenuItem onClick={(e) => {
                                e.stopPropagation();
                                handleViewDetails(run);
                              }}>
                                View Details
                              </DropdownMenuItem>
                              <DropdownMenuItem onClick={(e) => {
                                e.stopPropagation();
                                navigate(`/artifacts/${encodeURIComponent(run.id)}`);
                              }}>
                                View Artifacts
                              </DropdownMenuItem>
                              <DropdownMenuItem onClick={(e) => {
                                e.stopPropagation();
                                handleDownloadLogs(run);
                              }}>
                                Download Logs
                              </DropdownMenuItem>
                            </DropdownMenuContent>
                          </DropdownMenu>
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
          <div className="mt-4 flex items-center justify-between gap-4 text-sm text-muted-foreground">
            <span>
              {runsQuery.hasNextPage
                ? `Loaded ${allRuns.length} runs, newest first.`
                : `Loaded ${allRuns.length} runs.`}
            </span>
            {runsQuery.hasNextPage ? (
              <Button
                variant="secondary"
                disabled={runsQuery.isFetchingNextPage}
                onClick={() => void runsQuery.fetchNextPage()}
              >
                {runsQuery.isFetchingNextPage ? 'Loading older runs…' : 'Load older runs'}
              </Button>
            ) : null}
          </div>
        </div>
      </div>
    </div>
  );
};
