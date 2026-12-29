import { Link, useSearchParams } from 'react-router-dom';
import {
  BarChart,
  Bar,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ResponsiveContainer,
  LineChart,
  Line,
  Legend,
} from 'recharts';

import { Loading } from '@/core/components/ui/Loading';
import { Select } from '@/core/components/ui/Select';
import { RuntimeApiError } from '@/shared/runtime-api';
import { Badge } from '@/core/components/ui/Badge';
import { cn } from '@/shared/utils/cn';
import {
  useAnalyticsSummary,
  useRunsByDay,
  useRunsByAction,
} from '@/queries/analytics';

// Icon Props type
interface IconProps {
  className?: string;
}

// Base SVG Icon wrapper
function SvgIcon({
  className,
  size = "16",
  children
}: IconProps & {
  size?: string;
  children: React.ReactNode;
}): JSX.Element {
  return (
    <svg
      className={className}
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      {children}
    </svg>
  );
}

// Icon components
function ChartIcon({ className }: IconProps): JSX.Element {
  return (
    <SvgIcon className={className} size="24">
      <line x1="12" y1="20" x2="12" y2="10" />
      <line x1="18" y1="20" x2="18" y2="4" />
      <line x1="6" y1="20" x2="6" y2="16" />
    </SvgIcon>
  );
}

function CalendarIcon({ className }: IconProps): JSX.Element {
  return (
    <SvgIcon className={className}>
      <rect x="3" y="5" width="18" height="16" rx="2" />
      <path d="M7 3v4m10-4v4M3 10h18" />
    </SvgIcon>
  );
}

function ClockIcon({ className }: IconProps): JSX.Element {
  return (
    <SvgIcon className={className}>
      <circle cx="12" cy="12" r="10" />
      <polyline points="12 6 12 12 16 14" />
    </SvgIcon>
  );
}

function CheckCircleIcon({ className }: IconProps): JSX.Element {
  return (
    <SvgIcon className={className}>
      <path d="M22 11.08V12a10 10 0 1 1-5.93-9.14" />
      <polyline points="22 4 12 14.01 9 11.01" />
    </SvgIcon>
  );
}

function ActivityIcon({ className }: IconProps): JSX.Element {
  return (
    <SvgIcon className={className}>
      <polyline points="22 12 18 12 15 21 9 3 6 12 2 12" />
    </SvgIcon>
  );
}

// Summary Card Props
interface SummaryCardProps {
  title: string;
  value: string | number;
  subtitle?: string;
  icon: React.ComponentType<IconProps>;
}

// Summary Card Component
function SummaryCard({
  title,
  value,
  subtitle,
  icon: Icon,
}: SummaryCardProps): JSX.Element {
  return (
    <div className="rounded-lg border border-border bg-card p-6 shadow-sm transition-all duration-200 hover:shadow-md">
      <div className="flex items-center justify-between">
        <span className="text-sm font-medium text-muted-foreground">{title}</span>
        <div className="rounded-full bg-primary/10 p-2">
          <Icon className="h-4 w-4 text-primary" />
        </div>
      </div>
      <div className="mt-3 flex items-baseline gap-2">
        <span className="text-3xl font-bold text-card-foreground">{value}</span>
      </div>
      {subtitle && (
        <p className="mt-1 text-sm text-muted-foreground">{subtitle}</p>
      )}
    </div>
  );
}

// Format duration helper
function formatDuration(ms: number): string {
  if (ms < 1000) {
    return `${Math.round(ms)}ms`;
  }
  return `${(ms / 1000).toFixed(2)}s`;
}

// Calculate success rate
function calculateSuccessRate(passed: number, failed: number): string {
  const total = passed + failed;
  if (total === 0) return '0';
  return ((passed / total) * 100).toFixed(1);
}

// Get badge variant based on success rate
function getBadgeVariant(successRate: number): 'success' | 'warning' | 'error' {
  if (successRate >= 90) {
    return 'success';
  }
  if (successRate >= 70) {
    return 'warning';
  }
  return 'error';
}

const series = {
  total: ['Total', 'hsl(var(--primary))'],
  passed: ['Passed', 'hsl(var(--status-success))'],
  failed: ['Failed', 'hsl(var(--status-danger))'],
  not_run: ['Not run', 'light-dark(#7e22ce, #c4b5fd)'],
  running: ['Running', 'hsl(var(--status-warning))'],
  cancelled: ['Cancelled', 'hsl(var(--muted-foreground))'],
  other: ['Other', 'light-dark(#be185d, #f9a8d4)'],
} as const;
type Series = keyof typeof series;
const seriesKeys = Object.keys(series) as Series[];
const axisTick = { fontSize: 12, fill: 'hsl(var(--muted-foreground))' };
const tooltipText = { color: 'hsl(var(--card-foreground))' };
const tooltipProps = {
  contentStyle: {
    backgroundColor: 'hsl(var(--card))',
    border: '1px solid hsl(var(--border))',
    borderRadius: '8px',
  },
  labelStyle: tooltipText,
  itemStyle: tooltipText,
};
const legendLabel = (name: string) => <span className="text-card-foreground">{name}</span>;

function MetricFailure({ label, error, retry }: {
  label: string;
  error: Error;
  retry: () => void;
}) {
  const status = error instanceof RuntimeApiError ? error.status : 0;
  const message = status === 401 || status === 403
    ? `Access to ${label} denied.`
    : status === 404 || status === 501
      ? `This Runtime does not provide ${label}.`
      : `Could not load ${label}.`;
  return (
    <div role="alert" className="space-y-2">
      <p>{message}</p>
      <button className="focus-ring underline" type="button" onClick={retry}>Retry {label}</button>
    </div>
  );
}

function Freshness({ updated }: { updated: number }) {
  if (!updated) return null;
  const date = new Date(updated);
  return (
    <p className="text-xs text-muted-foreground">
      Last fetched <time dateTime={date.toISOString()}>{date.toLocaleString()}</time>
    </p>
  );
}

export function AnalyticsPage(): JSX.Element {
  const [params, setParams] = useSearchParams();
  const selectedDays = params.get('days');
  const days = selectedDays === '1' || selectedDays === '7' ? Number(selectedDays) : 30;
  const status = seriesKeys.find((key) => key !== 'total' && key === params.get('status')) ?? 'all';
  const selected: Series[] = status === 'all' ? seriesKeys : [status];
  function updateFilter(key: 'days' | 'status', value: string) {
    const next = new URLSearchParams(params);
    if (value === (key === 'days' ? '30' : 'all')) next.delete(key);
    else next.set(key, value);
    setParams(next);
  }

  const summaryQuery = useAnalyticsSummary();
  const daysQuery = useRunsByDay(days);
  const actionQuery = useRunsByAction();
  const summary = summaryQuery.error ? undefined : summaryQuery.data;
  const chartData = daysQuery.error ? [] : daysQuery.data ?? [];
  const runsByAction = actionQuery.error ? undefined : actionQuery.data;

  const empty = summary?.total_runs === 0 && !daysQuery.error && !actionQuery.error &&
    !daysQuery.isLoading && !actionQuery.isLoading &&
    !chartData.some(day => day.total) && !runsByAction?.length;

  return (
    <div className="h-full space-y-6 p-6 animate-fadeInUp [color-scheme:light] dark:[color-scheme:dark]">
      {/* Header */}
      <div className="rounded-lg border border-border bg-card p-6 shadow-sm">
        <div className="flex items-center gap-3">
          <div className="rounded-full bg-primary/10 p-2">
            <ChartIcon className="h-5 w-5 text-primary" />
          </div>
          <div>
            <h1 className="text-2xl font-semibold text-card-foreground">
              Analytics
            </h1>
            <p className="text-sm text-muted-foreground">
              Run counts use the visible Runtime history. Daily filters apply only to the UTC series.
            </p>
          </div>
        </div>
      </div>

      {empty && (
        <p role="status" className="text-muted-foreground">No analytics data yet</p>
      )}
      {summaryQuery.error ? (
        <MetricFailure label="summary metrics" error={summaryQuery.error} retry={() => void summaryQuery.refetch()} />
      ) : !summary ? (
        <Loading text="Loading summary metrics…" />
      ) : (
        <section aria-label="All-time Run metrics">
        <Freshness updated={summaryQuery.dataUpdatedAt} />
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <SummaryCard
          title="Total Runs"
          value={summary.total_runs.toLocaleString()}
          subtitle="All time"
          icon={ActivityIcon}
        />
        <SummaryCard
          title="Success Rate"
          value={summary.completed_runs ? `${summary.success_rate}%` : 'N/A'}
          subtitle={`Passed / (passed + failed), ${summary.completed_runs} runs`}
          icon={CheckCircleIcon}
        />
        <SummaryCard
          title="Avg Duration"
          value={summary.duration_samples ? formatDuration(summary.avg_duration_ms) : 'N/A'}
          subtitle={`${summary.duration_samples} passed or failed runs with duration`}
          icon={ClockIcon}
        />
        <SummaryCard
          title="Runs Today"
          value={summary.runs_today.toLocaleString()}
          subtitle="UTC calendar day"
          icon={CalendarIcon}
        />
      </div>

        </section>
      )}

      {/* Charts Section */}
      <div className="flex flex-wrap gap-4 text-sm font-medium">
        <label className="grid gap-1.5">
          UTC calendar days
          <Select className="text-foreground" value={days} onValueChange={value => updateFilter('days', value)}>
            <option value={1}>Today</option>
            <option value={7}>7 days</option>
            <option value={30}>30 days</option>
          </Select>
        </label>
        <label className="grid gap-1.5">
          Daily status
          <Select className="text-foreground" value={status} onValueChange={value => updateFilter('status', value)}>
            <option value="all">All statuses</option>
            {seriesKeys.filter(key => key !== 'total').map(key => (
              <option key={key} value={key}>{series[key][0]}</option>
            ))}
          </Select>
        </label>
      </div>
      <div className="grid gap-6 lg:grid-cols-2">
        {/* Runs Over Time Chart */}
        <div className="rounded-lg border border-border bg-card p-6 shadow-sm">
          <h2 className="mb-4 text-lg font-semibold text-card-foreground">
            Runs Over Time
          </h2>
          <p className="mb-4 text-sm text-muted-foreground">
            Daily run counts for the last {days} UTC calendar {days === 1 ? 'day' : 'days'}, including today. Summary and action metrics are all time.
          </p>
          {daysQuery.error ? (
            <MetricFailure label="daily counts" error={daysQuery.error} retry={() => void daysQuery.refetch()} />
          ) : daysQuery.isLoading ? (
            <Loading text="Loading daily counts…" />
          ) : chartData.length > 0 ? (
            <div className="h-[300px]">
              <ResponsiveContainer width="100%" height="100%">
                <LineChart data={chartData}>
                  <CartesianGrid
                    strokeDasharray="3 3"
                    className="stroke-border"
                  />
                  <XAxis dataKey="date" tick={axisTick} />
                  <YAxis tick={axisTick} />
                  <Tooltip {...tooltipProps} cursor={{ stroke: axisTick.fill }} />
                  <Legend formatter={legendLabel} />
                  {selected.map((key) => (
                    <Line key={key} type="monotone" dataKey={key} name={series[key][0]} stroke={series[key][1]} strokeWidth={2} dot={{ r: 3 }} isAnimationActive={false} />
                  ))}
                </LineChart>
              </ResponsiveContainer>
            </div>
          ) : (
            <div className="flex h-[300px] items-center justify-center text-muted-foreground">
              No data available
            </div>
          )}
          {chartData.length > 0 && (
            <>
              <Freshness updated={daysQuery.dataUpdatedAt} />
              <details className="mt-4">
                <summary>Daily counts table (UTC)</summary>
                <div className="overflow-x-auto">
                  <table className="w-full text-sm">
                    <thead><tr>
                      <th scope="col">Date</th>
                      {selected.map(key => <th key={key} scope="col">{series[key][0]}</th>)}
                    </tr></thead>
                    <tbody>{chartData.map(day => (
                      <tr key={day.date}>
                        <th scope="row">{day.date}</th>
                        {selected.map(key => (
                          <td key={key}>
                            {key === 'other' ? day[key] : (
                              <Link className="focus-ring underline" to={`/runs?${new URLSearchParams({
                                day: day.date, ...(key === 'total' ? {} : { status: key }),
                              })}`}>{day[key]}</Link>
                            )}
                          </td>
                        ))}
                      </tr>
                    ))}</tbody>
                  </table>
                </div>
              </details>
            </>
          )}
        </div>

        {/* Runs by Action Chart */}
        <div className="rounded-lg border border-border bg-card p-6 shadow-sm">
          <h2 className="mb-4 text-lg font-semibold text-card-foreground">
            Runs by Action
          </h2>
          <p className="mb-4 text-sm text-muted-foreground">
            Passed and failed runs for the top actions by total execution count; other statuses are excluded from these bars. Robot runs are not included in action breakdowns.
          </p>
          {runsByAction && <Freshness updated={actionQuery.dataUpdatedAt} />}
          {actionQuery.error ? (
            <MetricFailure label="action metrics" error={actionQuery.error} retry={() => void actionQuery.refetch()} />
          ) : actionQuery.isLoading ? (
            <Loading text="Loading action metrics…" />
          ) : runsByAction && runsByAction.length > 0 ? (
            <div className="h-[300px]">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart
                  data={runsByAction.slice(0, 10)}
                  layout="vertical"
                  margin={{ left: 20 }}
                >
                  <CartesianGrid
                    strokeDasharray="3 3"
                    className="stroke-border"
                    horizontal={true}
                    vertical={false}
                  />
                  <XAxis type="number" tick={axisTick} />
                  <YAxis
                    type="category"
                    dataKey="action_name"
                    tick={{ ...axisTick, fontSize: 11 }}
                    width={120}
                  />
                  <Tooltip {...tooltipProps} cursor={{ fill: 'hsl(var(--muted))' }} />
                  <Legend formatter={legendLabel} />
                  <Bar
                    dataKey="passed"
                    isAnimationActive={false}
                    name="Passed"
                    stackId="a"
                    fill={series.passed[1]}
                    radius={[0, 0, 0, 0]}
                  />
                  <Bar
                    dataKey="failed"
                    isAnimationActive={false}
                    name="Failed"
                    stackId="a"
                    fill={series.failed[1]}
                    radius={[0, 4, 4, 0]}
                  />
                </BarChart>
              </ResponsiveContainer>
            </div>
          ) : (
            <div className="flex h-[300px] items-center justify-center text-muted-foreground">
              No data available
            </div>
          )}
        </div>
      </div>

      {/* Action Performance Table */}
      {runsByAction && runsByAction.length > 0 && (
        <div className="rounded-lg border border-border bg-card p-6 shadow-sm">
          <h2 className="mb-4 text-lg font-semibold text-card-foreground">
            Action Performance
          </h2>
          <p className="mb-4 text-sm text-muted-foreground">
            Detailed performance metrics per action
          </p>
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead>
                <tr className="border-b border-border">
                  <th className="py-3 text-left text-sm font-medium text-muted-foreground">
                    Action
                  </th>
                  <th className="py-3 text-left text-sm font-medium text-muted-foreground">
                    Package
                  </th>
                  <th className="py-3 text-right text-sm font-medium text-muted-foreground">
                    Total Runs
                  </th>
                  <th className="py-3 text-right text-sm font-medium text-muted-foreground">
                    Success Rate
                  </th>
                  <th className="py-3 text-right text-sm font-medium text-muted-foreground">
                    Avg Duration
                  </th>
                </tr>
              </thead>
              <tbody>
                {runsByAction.map((action, index) => {
                  const successRate = calculateSuccessRate(action.passed, action.failed);
                  const successRateValue = parseFloat(successRate);
                  const badgeVariant = getBadgeVariant(successRateValue);

                  return (
                    <tr
                      key={`${action.package_name}-${action.action_name}`}
                      className={cn(
                        'border-b border-border/50 transition-colors hover:bg-muted/50',
                        'animate-fadeInUp'
                      )}
                      style={{ animationDelay: `${index * 30}ms` }}
                    >
                      <td className="py-3 font-medium text-card-foreground">
                        <Link to={`/runs?${new URLSearchParams({ action: action.action_name, package: action.package_name })}`}>{action.action_name}</Link>
                      </td>
                      <td className="py-3 text-muted-foreground">
                        {action.package_name}
                      </td>
                      <td className="py-3 text-right font-mono text-sm">
                        {action.total.toLocaleString()}
                      </td>
                      <td className="py-3 text-right">
                        {action.passed + action.failed ? <Badge variant={badgeVariant}>
                          {successRate}% ({action.passed + action.failed} completed)
                        </Badge> : 'N/A'}
                      </td>
                      <td className="py-3 text-right font-mono text-sm text-muted-foreground">
                        {action.duration_samples ? `${formatDuration(action.avg_duration_ms)} (${action.duration_samples} samples)` : 'N/A'}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}

export default AnalyticsPage;
