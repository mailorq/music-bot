from prometheus_client import Counter, Gauge, Histogram, start_http_server

SEARCH_REQUESTS = Counter(
    "music_search_requests_total", "search requests handled by the bot", ["outcome"]
)
SEARCH_CACHE = Counter("music_search_cache_total", "shared search cache lookups", ["outcome"])
SEARCH_LATENCY = Histogram(
    "music_search_seconds",
    "time to search configured sources",
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8),
)
PROVIDER_REQUESTS = Counter(
    "music_provider_requests_total", "provider search attempts", ["provider", "outcome"]
)
PROVIDER_LATENCY = Histogram(
    "music_provider_seconds",
    "provider search latency",
    ["provider"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8),
)
PROVIDER_ACTIVE = Gauge("music_provider_active", "active upstream calls", ["host"])
PROVIDER_CIRCUIT = Gauge("music_provider_circuit_open", "upstream circuit state", ["host"])
CALLBACK_REQUESTS = Counter(
    "music_callback_requests_total", "result callback requests", ["outcome"]
)
DOWNLOAD_ENQUEUE = Counter("music_download_enqueue_total", "download enqueue attempts", ["outcome"])
DIRECT_REQUESTS = Counter("music_direct_requests_total", "direct url requests", ["outcome"])
DIRECT_PROVIDER_REQUESTS = Counter(
    "music_direct_provider_requests_total", "direct metadata attempts", ["provider", "outcome"]
)
LOG_DROPPED = Counter(
    "music_log_records_dropped_total", "records discarded before output", ["reason"]
)
LOG_SINK_ERRORS = Counter("music_log_sink_errors_total", "output handler failures", ["sink"])


def start_metrics(port: int) -> None:
    start_http_server(port, addr="0.0.0.0")
