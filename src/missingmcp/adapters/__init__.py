from .base import (  # noqa: F401 - re-exported as the adapter API surface
    Adapter, LoginError, LoginOk, SecondFactorError, SecondFactorNeeded, WorkerForward,
)

# Adapters we have deliberately retired. The cleanup loop fully purges any data
# still keyed to these (see store.purge_adapter and docs/adr/0001). This is an
# EXPLICIT list on purpose — "retired" must never be inferred from absence in
# build_adapters, since a missing env var (e.g. WHOOP_*) would then masquerade as
# a retirement and delete live data.
RETIRED_ADAPTERS: frozenset[str] = frozenset({"rohlik", "garmin"})


def build_adapters(config) -> dict:
    # rohlik was a RemoteForward adapter here until 2026-07 — retired when Rohlík
    # shipped its own OAuth MCP (connect https://mcp.rohlik.cz/mcp directly).
    # The remote strategy stays first-class: see tests/test_remote_forward.py.
    # garmin was the worker-based adapter here until 2026-12 — retired by operator
    # decision (historical data only). adapters/garmin stays in the tree because
    # the test suite uses it to exercise the generic worker/OAuth machinery.
    adapters = {}
    # whoop needs an operator-registered WHOOP app; without credentials the
    # connector stays off (local dev, CI) — same pattern as BACKUP_S3_*.
    if config.whoop_client_id and config.whoop_client_secret:
        from .whoop import WhoopAdapter
        adapters["whoop"] = WhoopAdapter(config)
    if config.metis_bridge_url:
        from .metis import MetisAdapter, MetisChatGPTAdapter
        adapters["metis"] = MetisAdapter(config)
        adapters["metis-chatgpt"] = MetisChatGPTAdapter(config, shared=adapters["metis"])
    if config.asana_mcp_client_id:
        from .metis_asana import MetisAsanaAdapter
        adapters["metis-asana"] = MetisAsanaAdapter(config)
    return adapters
