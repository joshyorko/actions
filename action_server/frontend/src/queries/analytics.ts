import { useQuery } from '@tanstack/react-query';
import { baseUrl } from '@/shared/api-client';
import { RuntimeApiError } from '@/shared/runtime-api';

export interface AnalyticsSummary {
  total_runs: number;
  success_rate: number;
  avg_duration_ms: number;
  runs_today: number;
  completed_runs: number;
  duration_samples: number;
  status_counts?: {
    not_run: number;
    running: number;
    passed: number;
    failed: number;
    cancelled: number;
    other: number;
  };
}

export interface RunsByDay {
  date: string;
  total: number;
  passed: number;
  failed: number;
  not_run: number;
  running: number;
  cancelled: number;
  other: number;
}

export interface RunsByAction {
  action_name: string;
  package_name: string;
  total: number;
  passed: number;
  failed: number;
  avg_duration_ms: number;
  duration_samples: number;
}

// Fetch analytics data from the specified endpoint
async function fetchAnalytics<T>(endpoint: string, signal: AbortSignal): Promise<T> {
  const response = await fetch(`${baseUrl}/api/analytics/${endpoint}`, { signal });
  if (!response.ok) {
    throw new RuntimeApiError(response.status, 'Analytics data unavailable.');
  }
  return response.json() as Promise<T>;
}

// Analytics query configuration
const ANALYTICS_CONFIG = {
  refetchInterval: 30000, // Refetch every 30 seconds
  staleTime: 10000, // Consider data stale after 10 seconds
} as const;

export function useAnalyticsSummary() {
  return useQuery({
    queryKey: ['analytics', 'summary'],
    queryFn: ({ signal }) => fetchAnalytics<AnalyticsSummary>('summary', signal),
    ...ANALYTICS_CONFIG,
  });
}

export function useRunsByDay(days: number = 30) {
  return useQuery({
    queryKey: ['analytics', 'runs-by-day', days],
    queryFn: ({ signal }) => fetchAnalytics<RunsByDay[]>(`runs-by-day?days=${days}`, signal),
    ...ANALYTICS_CONFIG,
  });
}

export function useRunsByAction() {
  return useQuery({
    queryKey: ['analytics', 'runs-by-action'],
    queryFn: ({ signal }) => fetchAnalytics<RunsByAction[]>('runs-by-action', signal),
    ...ANALYTICS_CONFIG,
  });
}
