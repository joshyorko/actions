import { Link, useLocation } from "react-router-dom";
import { cn } from "@/shared/utils/cn";
import { useTheme } from "@/shared/hooks/useTheme";
import { useEffect, useRef, useState } from "react";
import { OpenApiIcon } from "@/shared/components/Icons";
import { decrypt, encrypt } from "@/shared/utils/encryption";

const items = [
    ["Overview", "/overview"],
    ["Runs", "/runs"],
    ["Work Items", "/work-items"],
    ["Analytics", "/analytics"],
    ["Actions", "/actions"],
    ["Robots", "/robots"],
    ["Schedules", "/schedules"],
] as const;

const iconPaths: Record<(typeof items)[number][1], string> = {
    "/overview": "M3 10 12 3l9 7v10h-6v-6H9v6H3z",
    "/runs": "M5 4v16l14-8z",
    "/work-items": "M4 5h16v15H4z M8 3v4 M16 3v4 M8 12l2 2 5-5",
    "/analytics": "M4 20h16 M6 17v-5 M11 17V7 M16 17V4",
    "/actions": "M12 3l2 6 6 3-6 2-2 6-2-6-6-2 6-3z",
    "/robots": "M5 8h14v11H5z M12 3v5 M8 12h.1 M16 12h.1 M8 16h8",
    "/schedules": "M4 5h16v15H4z M8 3v4 M16 3v4 M4 10h16 M8 14h2",
};

function NavIcon({ path }: { path: (typeof items)[number][1] }) {
    return (
        <svg
            aria-hidden="true"
            width="20"
            height="20"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.8"
            strokeLinecap="round"
            strokeLinejoin="round"
            className="shrink-0"
        >
            <path d={iconPaths[path]} />
        </svg>
    );
}

export const RuntimeNavigation = ({
    isMobileOpen = false,
    onNavigate,
}: {
    isMobileOpen?: boolean;
    onNavigate?: () => void;
}) => {
    const location = useLocation();
    const [isCollapsed, setIsCollapsed] = useState(false);
    const [storageLoaded, setStorageLoaded] = useState(false);
    const preferenceChanged = useRef(false);
    useEffect(() => {
        let mounted = true;
        async function restore() {
            try {
                const raw = window.localStorage.getItem("sidebar-collapsed");
                let value = raw ? JSON.parse(raw) : false;
                if (
                    value &&
                    typeof value === "object" &&
                    value.__encrypted__ === 1
                ) {
                    value = JSON.parse(await decrypt(value.encryptedData));
                }
                if (
                    mounted &&
                    !preferenceChanged.current &&
                    typeof value === "boolean"
                )
                    setIsCollapsed(value);
            } catch {
                // Storage can be unavailable or contain a stale preference.
            } finally {
                if (mounted) setStorageLoaded(true);
            }
        }
        void restore();
        return () => {
            mounted = false;
        };
    }, []);
    useEffect(() => {
        if (!storageLoaded) return;
        let cancelled = false;
        async function save() {
            try {
                let value = JSON.stringify(isCollapsed);
                if (window.ENCRYPTION_KEY) {
                    value = JSON.stringify({
                        __encrypted__: 1,
                        encryptedData: await encrypt(value),
                    });
                }
                if (!cancelled)
                    window.localStorage.setItem("sidebar-collapsed", value);
            } catch {
                // Navigation remains usable without storage.
            }
        }
        void save();
        return () => {
            cancelled = true;
        };
    }, [isCollapsed, storageLoaded]);
    const changeCollapsed = (value: boolean) => {
        preferenceChanged.current = true;
        setIsCollapsed(value);
    };
    const { theme, cycleTheme } = useTheme();
    const [showDiscovery, setShowDiscovery] = useState(false);
    const activePath = /^\/(logs|artifacts)(\/|$)/.test(location.pathname)
        ? "/runs"
        : location.pathname;
    return (
        <aside
            className={cn(
                "sidebar flex flex-col border-r border-sidebar-border/50 transition-all duration-200",
                isCollapsed ? "w-16" : "w-64",
                isMobileOpen && "open",
            )}
        >
            <div
                className={cn(
                    "flex h-16 items-center border-b border-sidebar-border/30",
                    isCollapsed
                        ? "justify-center px-2"
                        : "justify-between px-4",
                )}
            >
                {!isCollapsed && (
                    <span className="text-base font-semibold text-sidebar-foreground">
                        Actions Runtime
                    </span>
                )}
                <button
                    type="button"
                    onClick={cycleTheme}
                    className="rounded-lg p-2 text-sidebar-foreground/70 hover:bg-sidebar-accent/20"
                    aria-label={`Toggle theme (current: ${theme})`}
                    title={`Theme: ${theme}`}
                >
                    {theme === "dark" ? "☾" : theme === "light" ? "☀" : "◐"}
                </button>
            </div>
            <div
                className={cn(
                    "flex py-2",
                    isCollapsed ? "justify-center" : "justify-end px-3",
                )}
            >
                <button
                    type="button"
                    onClick={() => changeCollapsed(!isCollapsed)}
                    className="rounded-md px-2 py-1 text-sidebar-foreground/70 hover:bg-sidebar-accent/20"
                    aria-label={
                        isCollapsed ? "Expand sidebar" : "Collapse sidebar"
                    }
                >
                    {isCollapsed ? "→" : "←"}
                </button>
            </div>
            <nav
                className={cn(
                    "flex-1 space-y-1 py-2",
                    isCollapsed ? "px-2" : "px-3",
                )}
                aria-label="Runtime navigation"
            >
                {items.map(([label, path]) => (
                    <Link
                        key={path}
                        to={path}
                        onClick={onNavigate}
                        className={cn(
                            "sidebar-nav-item sidebar-nav-item-lg",
                            (activePath === path ||
                                activePath.startsWith(`${path}/`)) &&
                                "active",
                            isCollapsed && "justify-center px-0",
                        )}
                        aria-label={label}
                        aria-current={
                            activePath === path ||
                            activePath.startsWith(`${path}/`)
                                ? "page"
                                : undefined
                        }
                        title={isCollapsed ? label : undefined}
                    >
                        <NavIcon path={path} />
                        {!isCollapsed && label}
                    </Link>
                ))}
                <button
                    type="button"
                    className="sidebar-nav-item sidebar-nav-item-lg w-full"
                    onClick={() => window.open("/openapi.json", "_blank")}
                    title={isCollapsed ? "OpenAPI spec" : undefined}
                    aria-label="OpenAPI spec"
                >
                    <span aria-hidden="true">
                        <OpenApiIcon />
                    </span>
                    {!isCollapsed && "OpenAPI spec"}
                </button>
                <button
                    type="button"
                    className="sidebar-nav-item w-full text-left"
                    aria-expanded={showDiscovery}
                    onClick={() => {
                        if (isCollapsed) changeCollapsed(false);
                        setShowDiscovery(!showDiscovery);
                    }}
                    title={isCollapsed ? "Canvas and Data access" : undefined}
                    aria-label="Canvas and Data access"
                >
                    <span aria-hidden="true">ⓘ</span>
                    {!isCollapsed && "Canvas and Data access"}
                </button>
                {showDiscovery && !isCollapsed && (
                    <div className="space-y-2 px-3 pb-3 text-sm text-sidebar-foreground">
                        <p>
                            Canvas opens in an MCP Apps-compatible host
                            connected to a configured Runtime. For HTTP, use
                            that instance’s <code>/mcp</code> endpoint and its
                            required credentials. Ask the host to use{" "}
                            <code>canvas_open</code>.
                        </p>
                        <p>
                            <code>ui://action-canvas/v1/canvas.html</code> is an
                            MCP resource, not a browser URL. Availability
                            depends on the host, Runtime configuration, and your
                            access.
                        </p>
                        <p>
                            Data and Knowledge results require an authorized
                            host integration. This admin console does not
                            provide a general query or result browser.
                        </p>
                    </div>
                )}
            </nav>
        </aside>
    );
};
