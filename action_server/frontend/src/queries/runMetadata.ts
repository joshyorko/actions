import { useQuery } from '@tanstack/react-query';
import { getRunMetadata } from '@/shared/runtime-api';
import { RunStatus } from '@/shared/types';

export const useRunMetadata = (runId: string) => useQuery({
  queryKey: ['runtime', 'run-metadata', runId],
  queryFn: ({ signal }) => getRunMetadata(runId, signal),
  enabled: Boolean(runId),
  refetchInterval: (query) => query.state.data?.status === RunStatus.RUNNING || query.state.data?.status === RunStatus.NOT_RUN ? 5000 : false,
});
