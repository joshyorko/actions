import { useState, useMemo, useRef, useEffect } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { Button } from '@/core/components/ui/Button';
import { Input } from '@/core/components/ui/Input';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/core/components/ui/Table';
import { Badge } from '@/core/components/ui/Badge';
import { Loading } from '@/core/components/ui/Loading';
import { ErrorBanner } from '@/core/components/ui/ErrorBanner';
import { DropdownMenu, DropdownMenuTrigger, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator } from '@/core/components/ui/DropdownMenu';
import { Select, SelectItem } from '@/core/components/ui/Select';
import { ScheduleForm } from '@/core/components/schedules/ScheduleForm';
import {
  useSchedules,
  useScheduleExecutions,
  useToggleSchedule,
  useTriggerSchedule,
  useDeleteSchedule,
} from '@/queries/schedules';
import { Schedule } from '@/shared/types';
import { cn } from '@/shared/utils/cn';
import { getStaggerDelay } from '@/shared/utils/animations';
import { copyToClipboard, downloadAsJson } from '@/shared/utils/helpers';

// Icons
const ClockIcon = ({ className }: { className?: string }) => (
  <svg className={className} width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="12" cy="12" r="10" />
    <polyline points="12 6 12 12 16 14" />
  </svg>
);

const PlayIcon = ({ className }: { className?: string }) => (
  <svg className={className} width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <polygon points="5 3 19 12 5 21 5 3" />
  </svg>
);

const PauseIcon = ({ className }: { className?: string }) => (
  <svg className={className} width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="6" y="4" width="4" height="16" />
    <rect x="14" y="4" width="4" height="16" />
  </svg>
);

const formatSchedule = (schedule: Schedule): string => {
  if (schedule.schedule_type === 'interval' && schedule.interval_seconds) {
    const seconds = schedule.interval_seconds;
    if (seconds < 60) return `Every ${seconds}s`;
    if (seconds < 3600) return `Every ${Math.floor(seconds / 60)}m`;
    if (seconds < 86400) return `Every ${Math.floor(seconds / 3600)}h`;
    return `Every ${Math.floor(seconds / 86400)}d`;
  }
  if (schedule.schedule_type === 'cron') {
    return schedule.cron_expression || 'Cron';
  }
  if (schedule.schedule_type === 'weekday' && schedule.weekday_config) {
    return `${schedule.weekday_config.days.length} days @ ${schedule.weekday_config.time}`;
  }
  if (schedule.schedule_type === 'once') {
    return 'One-time';
  }
  return schedule.schedule_type;
};

function scheduleTimeZone(timezone: string | null | undefined): { zone: string; recognized: boolean } {
  if (timezone) {
    try {
      new Intl.DateTimeFormat(undefined, { timeZone: timezone });
      return { zone: timezone, recognized: true };
    } catch {
      // The browser may not recognize a timezone supported by the server.
    }
  }
  return { zone: 'UTC', recognized: false };
}

function ScheduleTime({ value, zone }: { value: string | null | undefined; zone: string }) {
  if (!value || !/(?:Z|[+-]\d{2}:\d{2})$/i.test(value)) return <span>Time unavailable</span>;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return <span>Time unavailable</span>;
  return <time dateTime={value}>{new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short', timeZone: zone }).format(date)}</time>;
}

function LastExecution({ scheduleId, zone }: { scheduleId: string; zone: string }) {
  const { data, isLoading, isFetching, dataUpdatedAt, error } = useScheduleExecutions(scheduleId, { limit: 1 });
  if (isLoading) return <span>Loading execution history…</span>;
  if (error || !data) return <span>Execution history unavailable</span>;
  const execution = data[0];
  if (!execution) return <span>No recorded execution</span>;
  return (
    <div>
      <span>{execution.status}</span>{' · '}
      <ScheduleTime value={execution.actual_start_time} zone={zone} />
      {execution.run_id && (
        <> · <Link className="underline" to={`/logs/${encodeURIComponent(execution.run_id)}`}>View Run logs</Link></>
      )}
      {execution.error_message && <div>Error: <span>{execution.error_message}</span></div>}
      {execution.error_code && <div>Error code: <span>{execution.error_code}</span></div>}
      {execution.skip_reason && <div>Skip reason: <span>{execution.skip_reason}</span></div>}
      {isFetching && <div className="text-xs text-muted-foreground">Refreshing…</div>}
      {dataUpdatedAt > 0 && <div className="text-xs text-muted-foreground">Fetched {new Date(dataUpdatedAt).toLocaleString()}</div>}
    </div>
  );
}

export function SchedulesPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [formOpen, setFormOpen] = useState(false);
  const [editingSchedule, setEditingSchedule] = useState<Schedule | undefined>();
  const [copiedId, setCopiedId] = useState<string | null>(null);

  // Track if component has mounted to prevent re-animation on filter/selection changes
  const hasMounted = useRef(false);
  useEffect(() => {
    hasMounted.current = true;
  }, []);

  const currentSearch = searchParams.get('search') || '';
  const status = searchParams.get('status');
  const statusFilter = status === 'enabled' || status === 'disabled' ? status : 'all';
  const [feedback, setFeedback] = useState<string | null>(null);
  const triggering = useRef(false);

  const { data: schedules, isLoading, error } = useSchedules();
  const toggleSchedule = useToggleSchedule();
  const triggerSchedule = useTriggerSchedule();
  const deleteSchedule = useDeleteSchedule();

  const filteredSchedules = useMemo(() => {
    if (!schedules) return [];
    let filtered = schedules.filter((s) => statusFilter === 'all' || s.enabled === (statusFilter === 'enabled'));

    if (currentSearch.trim()) {
      const lowered = currentSearch.toLowerCase();
      filtered = filtered.filter((s) =>
        s.id.toLowerCase() === lowered ||
        s.name.toLowerCase().includes(lowered) ||
        s.description?.toLowerCase().includes(lowered)
      );
    }

    filtered.sort((a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime());

    return filtered;
  }, [schedules, currentSearch, statusFilter]);

  const handleEdit = (schedule: Schedule) => {
    setEditingSchedule(schedule);
    setFormOpen(true);
  };

  const handleDelete = async (scheduleId: string) => {
    if (!confirm('Are you sure you want to delete this schedule?')) return;
    try {
      await deleteSchedule.mutateAsync(scheduleId);
    } catch (error) {
      setFeedback(`Delete failed: ${error instanceof Error ? error.message : 'Unknown error'}`);
    }
  };

  const handleToggle = async (schedule: Schedule) => {
    if (!confirm(`${schedule.enabled ? 'Disable' : 'Enable'} schedule "${schedule.name}"?`)) return;
    try {
      const acknowledgement = await toggleSchedule.mutateAsync({
        scheduleId: schedule.id,
        enabled: !schedule.enabled,
      });
      setFeedback(`Schedule ${acknowledgement.status}; refreshing schedule state.`);
    } catch (error) {
      setFeedback(`Update failed: ${error instanceof Error ? error.message : 'Unknown error'}`);
    }
  };

  const handleTrigger = async (scheduleId: string) => {
    if (triggering.current || !confirm('Trigger this schedule now?')) return;
    triggering.current = true;
    setFeedback('Trigger request in progress.');
    try {
      const execution = await triggerSchedule.mutateAsync(scheduleId);
      setFeedback(`Trigger acknowledged. Execution status: ${execution.status}.`);
    } catch {
      setFeedback('Trigger response unavailable. The execution may have started. Check history before retrying.');
    } finally {
      triggering.current = false;
    }
  };

  const handleNewSchedule = () => {
    setEditingSchedule(undefined);
    setFormOpen(true);
  };

  const handleCopySchedule = async (schedule: Schedule) => {
    const config = {
      name: schedule.name,
      description: schedule.description,
      schedule_type: schedule.schedule_type,
      cron_expression: schedule.cron_expression,
      interval_seconds: schedule.interval_seconds,
      weekday_config: schedule.weekday_config,
      timezone: schedule.timezone,
      inputs: schedule.inputs,
    };
    const success = await copyToClipboard(JSON.stringify(config, null, 2));
    if (success) {
      setCopiedId(schedule.id);
      setTimeout(() => setCopiedId(null), 2000);
    }
  };

  const handleExportSchedule = (schedule: Schedule) => {
    downloadAsJson(schedule, `schedule-${schedule.name.toLowerCase().replace(/\s+/g, '-')}`);
  };

  const handleExportAllSchedules = () => {
    if (filteredSchedules.length > 0) {
      downloadAsJson(filteredSchedules, 'schedules-export');
    }
  };

  if (isLoading) {
    return (
      <div className="flex h-full items-center justify-center">
        <Loading text="Loading schedules..." />
      </div>
    );
  }

  if (error) {
    return (
      <div className="p-6">
        <ErrorBanner message={`Unable to load schedules: ${error instanceof Error ? error.message : 'Unknown error'}`} />
      </div>
    );
  }

  if (!schedules || schedules.length === 0) {
    return (
      <div className="h-full space-y-4 p-6 animate-fadeInUp">
        <div className="flex flex-col items-center justify-center rounded-lg border border-dashed border-border bg-muted/30 p-12 text-center min-h-[400px]">
          <div className="mb-4 rounded-full bg-primary/10 p-4">
            <ClockIcon className="h-8 w-8 text-primary" />
          </div>
          <h2 className="text-lg font-semibold text-foreground">No schedules yet</h2>
          <p className="mt-2 max-w-sm text-sm text-muted-foreground">
            Create your first schedule to automate action execution at specified times.
          </p>
          <Button className="mt-6" onClick={handleNewSchedule}>
            Create Schedule
          </Button>
        </div>
        <ScheduleForm
          open={formOpen}
          onOpenChange={setFormOpen}
          schedule={editingSchedule}
        />
      </div>
    );
  }

  return (
    <div className="h-full space-y-6 p-6 animate-fadeInUp">
      {feedback && <p role="status" className="text-sm">{feedback}</p>}
      {/* Main Card */}
      <div className="rounded-lg border border-border bg-card shadow-sm">
        <div className="flex flex-col gap-4 border-b border-border p-6 sm:flex-row sm:items-center sm:justify-between">
          <div className="space-y-1">
            <h1 className="text-2xl font-semibold text-card-foreground">Schedules</h1>
            <p className="text-sm text-muted-foreground">
              Manage automated execution schedules for your actions.
            </p>
          </div>
          <div className="flex w-full gap-2 sm:w-auto">
            <Input
              value={currentSearch}
              placeholder="Search schedules..."
              className="transition-all duration-200 focus:scale-[1.02] motion-reduce:focus:scale-100"
              onChange={(event) => {
                const value = event.target.value;
                if (!value) {
                  searchParams.delete('search');
                  setSearchParams(searchParams, { replace: true });
                } else {
                  searchParams.set('search', value);
                  setSearchParams(searchParams, { replace: true });
                }
              }}
            />
            <Select
              value={statusFilter}
              aria-label="Filter schedules by status"
              onValueChange={(value) => {
                const next = new URLSearchParams(searchParams);
                if (value === 'all') next.delete('status');
                else next.set('status', value);
                setSearchParams(next, { replace: true });
              }}
              className={cn(
                "w-[140px]",
                statusFilter === 'enabled' && "border-success/50 ring-1 ring-success/20",
                statusFilter === 'disabled' && "border-muted-foreground/50 ring-1 ring-muted-foreground/20"
              )}
            >
              <SelectItem value="all">All Statuses</SelectItem>
              <SelectItem value="enabled">Enabled</SelectItem>
              <SelectItem value="disabled">Disabled</SelectItem>
            </Select>
            <Button variant="ghost" onClick={() => {
              setSearchParams({});
            }}>
              Reset
            </Button>
            <Button variant="outline" onClick={handleExportAllSchedules} disabled={filteredSchedules.length === 0}>
              Export All
            </Button>
            <Button onClick={handleNewSchedule}>
              New Schedule
            </Button>
          </div>
        </div>

        <div className="p-6">
          {filteredSchedules.length === 0 && (
            <p className="mb-4 text-sm text-muted-foreground">No schedules match these filters.</p>
          )}
          <div className="overflow-x-auto rounded-md border border-border">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Name</TableHead>
                  <TableHead>Schedule</TableHead>
                  <TableHead>Next planned</TableHead>
                  <TableHead>Latest actual start</TableHead>
                  <TableHead>Status</TableHead>
                  <TableHead className="w-20 text-right">Actions</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {filteredSchedules.map((schedule, index) => {
                  const { zone, recognized } = scheduleTimeZone(schedule.timezone);
                  return <TableRow
                    key={schedule.id}
                    className={cn(
                      'hover:bg-muted/50 transition-all duration-200',
                      !hasMounted.current && 'animate-fadeInUp motion-reduce:animate-none'
                    )}
                    style={!hasMounted.current ? getStaggerDelay(index, 30) : undefined}
                  >
                    <TableCell>
                      <div className="flex flex-col gap-0.5">
                        <span className="font-medium text-card-foreground">{schedule.name}</span>
                        {schedule.action_name && <span className="text-xs text-muted-foreground">{schedule.action_name}</span>}
                        {schedule.description && (
                          <span className="text-xs text-muted-foreground truncate max-w-[300px]">
                            {schedule.description}
                          </span>
                        )}
                      </div>
                    </TableCell>
                    <TableCell>
                      <code className="rounded bg-muted px-2 py-1 text-xs font-mono">
                        {formatSchedule(schedule)}
                      </code>
                      <div className="text-xs text-muted-foreground">
                        {recognized ? `Times shown in ${zone}` : `Timezone ${schedule.timezone || '(missing)'} is not recognized by this browser; times shown in UTC`}
                      </div>
                    </TableCell>
                    <TableCell className="text-sm text-muted-foreground">
                      {schedule.next_run_at ? <ScheduleTime value={schedule.next_run_at} zone={zone} /> : 'No next planned time'}
                    </TableCell>
                    <TableCell className="text-sm text-muted-foreground">
                      <LastExecution scheduleId={schedule.id} zone={zone} />
                    </TableCell>
                    <TableCell>
                      <Badge variant={schedule.enabled ? 'success' : 'neutral'}>
                        {schedule.enabled ? 'Enabled' : 'Disabled'}
                      </Badge>
                    </TableCell>
                    <TableCell className="text-right">
                      <div className="flex items-center justify-end gap-1">
                        <Button
                          variant="ghost"
                          size="icon"
                          onClick={() => handleToggle(schedule)}
                          disabled={toggleSchedule.isPending}
                          title={schedule.enabled ? 'Disable' : 'Enable'}
                          aria-label={`${schedule.enabled ? 'Disable' : 'Enable'} ${schedule.name}`}
                        >
                          {schedule.enabled ? (
                            <PauseIcon className="h-4 w-4" />
                          ) : (
                            <PlayIcon className="h-4 w-4" />
                          )}
                        </Button>
                        <DropdownMenu>
                          <DropdownMenuTrigger asChild>
                            <Button variant="ghost" size="icon" aria-label="More actions">
                              <svg className="h-4 w-4" viewBox="0 0 24 24" fill="currentColor">
                                <circle cx="5" cy="12" r="2" />
                                <circle cx="12" cy="12" r="2" />
                                <circle cx="19" cy="12" r="2" />
                              </svg>
                            </Button>
                          </DropdownMenuTrigger>
                          <DropdownMenuContent align="end">
                            <DropdownMenuItem disabled={triggerSchedule.isPending} onClick={() => handleTrigger(schedule.id)}>
                              Trigger Now
                            </DropdownMenuItem>
                            <DropdownMenuItem onClick={() => handleEdit(schedule)}>
                              Edit
                            </DropdownMenuItem>
                            <DropdownMenuSeparator />
                            <DropdownMenuItem onClick={() => handleCopySchedule(schedule)}>
                              {copiedId === schedule.id ? 'Copied!' : 'Copy Config'}
                            </DropdownMenuItem>
                            <DropdownMenuItem onClick={() => handleExportSchedule(schedule)}>
                              Export JSON
                            </DropdownMenuItem>
                            <DropdownMenuSeparator />
                            <DropdownMenuItem
                              onClick={() => handleDelete(schedule.id)}
                              className="text-destructive"
                            >
                              Delete
                            </DropdownMenuItem>
                          </DropdownMenuContent>
                        </DropdownMenu>
                      </div>
                    </TableCell>
                  </TableRow>;
                })}
              </TableBody>
            </Table>
          </div>
        </div>
      </div>

      <ScheduleForm
        open={formOpen}
        onOpenChange={(open) => {
          setFormOpen(open);
          if (!open) {
            setEditingSchedule(undefined);
          }
        }}
        schedule={editingSchedule}
      />
    </div>
  );
}
