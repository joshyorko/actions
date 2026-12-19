import type { ReactNode } from "react";
import { useEffect, useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ActionServerContext } from "@/shared/context/actionServerContext";
import type { ViewSettings } from "@/shared/context/actionServerContext";
import { useLocalStorage } from "@/shared/hooks/useLocalStorage";
import {
    useRuntimeActions,
    useRuntimeConfig,
    useRuntimeRunPages,
    useRuntimeWebsocketStatus,
} from "@/queries/runtime";
import { subscribeRuntimeEvents } from "@/shared/runtime-events";
import { RuntimeApiError } from "@/shared/runtime-api";

const ActionServerProvider = ({
    children,
    queryClient,
}: {
    children: ReactNode;
    queryClient: QueryClient;
}) => {
    const [viewSettings, setViewSettings] = useLocalStorage<ViewSettings>(
        "view-settings",
        { theme: "dark" },
    );
    const actions = useRuntimeActions();
    const runs = useRuntimeRunPages();
    const live = useRuntimeWebsocketStatus();
    const config = useRuntimeConfig();

    useEffect(() => {
        return subscribeRuntimeEvents(queryClient);
    }, [queryClient]);

    return (
        <ActionServerContext.Provider
            value={{
                viewSettings,
                setViewSettings,
                loadedRuns: {
                    data: runs.data?.pages.flat(),
                    isPending: runs.isPending,
                    errorMessage: runs.error?.message,
                    errorStatus:
                        runs.error instanceof RuntimeApiError
                            ? runs.error.status
                            : undefined,
                    updatedAt: runs.dataUpdatedAt,
                    refreshing: runs.isFetching,
                    refresh: () => void runs.refetch(),
                    livePhase: live.data.phase,
                },
                loadedActions: {
                    data: actions.data,
                    isPending: actions.isPending,
                    errorMessage: actions.error?.message,
                    errorStatus:
                        actions.error instanceof RuntimeApiError
                            ? actions.error.status
                            : undefined,
                },
                loadedServerConfig: {
                    data: config.data,
                    isPending: config.isPending,
                    errorMessage: config.error?.message,
                },
                setLoadedRuns: () => undefined,
                setLoadedActions: () => undefined,
                setLoadedServerConfig: () => undefined,
            }}
        >
            {children}
        </ActionServerContext.Provider>
    );
};

export const RuntimeProviders = ({ children }: { children: ReactNode }) => {
    const [queryClient] = useState(
        () =>
            new QueryClient({
                defaultOptions: {
                    queries: {
                        staleTime: 30_000,
                        refetchOnWindowFocus: false,
                        retry: false,
                    },
                },
            }),
    );

    useEffect(() => () => queryClient.clear(), [queryClient]);

    return (
        <QueryClientProvider client={queryClient}>
            <ActionServerProvider queryClient={queryClient}>
                {children}
            </ActionServerProvider>
        </QueryClientProvider>
    );
};
