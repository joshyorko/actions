import asyncio
import json
import platform
import statistics
import time
import tracemalloc
from types import SimpleNamespace

from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper


async def invoke(**kwargs):
    return "fixture"


def benchmark(size):
    options = json.dumps(
        {
            "read_only_hint": True,
            "destructive_hint": False,
            "_meta": {"actions.catalog": {"categories": ["Bench fixture"]}},
        }
    )
    helper = McpServerSetupHelper()
    start = time.perf_counter()
    for index in range(size):
        name = f"lookup_benchmark_record_{index:05}"
        helper.register_action(
            invoke,
            SimpleNamespace(name="fixture"),
            SimpleNamespace(
                name=name,
                options=options,
                input_schema='{"type":"object","properties":{"record":{"type":"string"}}}',
                output_schema='{"type":"string"}',
            ),
            name,
            "Find a synthetic catalog record by exact ID.",
        )
    admission_ms = (time.perf_counter() - start) * 1000
    start = time.perf_counter()
    projection = helper._catalog_projection()
    projection_ms = (time.perf_counter() - start) * 1000
    times = []
    for _ in range(25):
        start = time.perf_counter()
        page = projection.search("lookup benchmark record", limit=20)
        times.append((time.perf_counter() - start) * 1000)
    start = time.perf_counter()
    compact = McpServerSetupHelper(compact_discovery=True)
    compact.publish_validated_catalog(helper)
    compact._catalog_projection()
    refresh_ms = (time.perf_counter() - start) * 1000

    def list_size(instance):
        view = asyncio.run(instance._list_tools(SimpleNamespace(), None))
        return {
            "tools": len(view.tools),
            "bytes": len(view.model_dump_json(by_alias=True).encode()),
        }

    tracemalloc.start()
    compact._catalog_projection_cache = None
    compact._catalog_projection()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "entries": size,
        "admission_ms": admission_ms,
        "cold_projection_ms": projection_ms,
        "refresh_ms": refresh_ms,
        "cold_search_ms": times[0],
        "warm_p50_ms": statistics.median(times[1:]),
        "warm_p95_ms": sorted(times[1:])[22],
        "projection_peak_bytes": peak,
        "page_bytes": len(json.dumps(page).encode()),
        "full": list_size(helper),
        "compact": list_size(compact),
    }


print(
    json.dumps(
        {
            "machine": platform.machine(),
            "python": platform.python_version(),
            "workload": "one local package; read-only ordinary tools; 25 same broad lexical searches",
            "results": [benchmark(size) for size in (1000, 10000)],
        },
        indent=2,
    )
)
