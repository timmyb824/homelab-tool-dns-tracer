import json
import logging
import math
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import dns.resolver
import icmplib
import yaml
from prometheus_client import Counter, Gauge, start_http_server

CONFIG_FILE = os.environ.get("DNS_EXPORTER_CONFIG", "config.yaml")
PING_COUNT = 5
PING_INTERVAL_SECONDS = 0.5
PING_TIMEOUT_SECONDS = 2
SPEEDTEST_TIMEOUT_SECONDS = 180
SPEEDTEST_DEFAULT_INTERVAL_SECONDS = 3600

# --- Logging setup ---
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=os.environ.get("LOG_LEVEL", "INFO"),
)
logger = logging.getLogger("dnstrace-exporter")


# --- Config validation ---
def validate_config(config):
    """Validate config file"""
    errors = []
    if not isinstance(config, dict):
        errors.append("Top-level config must be a mapping/object.")

    for field in ["servers", "queries"]:
        if field not in config:
            errors.append(f"Missing required field: '{field}'")
        elif not isinstance(config[field], list) or not config[field]:
            errors.append(f"'{field}' must be a non-empty list.")

    if "servers" in config:
        for i, server in enumerate(config["servers"]):
            if not isinstance(server, dict):
                errors.append(f"servers[{i}] must be a mapping/object.")
            else:
                errors.extend(
                    f"servers[{i}] missing field: '{f}'"
                    for f in ["name", "address"]
                    if f not in server
                )
    if "queries" in config:
        for i, query in enumerate(config["queries"]):
            if not isinstance(query, dict):
                errors.append(f"queries[{i}] must be a mapping/object.")
            else:
                errors.extend(
                    f"queries[{i}] missing field: '{f}'"
                    for f in ["name", "type"]
                    if f not in query
                )
    for section in ["entrypoints", "ping_targets"]:
        if section in config:
            for i, entry in enumerate(config[section]):
                if not isinstance(entry, dict):
                    errors.append(f"{section}[{i}] must be a mapping/object.")
                else:
                    errors.extend(
                        f"{section}[{i}] missing field: '{f}'"
                        for f in ["name", "address"]
                        if f not in entry
                    )
    if isinstance(config.get("ping_targets"), list):
        targets = [t for t in config["ping_targets"] if isinstance(t, dict)]
        errors.extend(
            f"ping_targets {field} must be a string, got {target[field]!r}"
            for target in targets
            for field in ["name", "address"]
            if field in target and not isinstance(target[field], str)
        )
        names = [t["name"] for t in targets if isinstance(t.get("name"), str)]
        errors.extend(
            f"ping_targets name must be unique, duplicated: '{n}'"
            for n in sorted({n for n in names if names.count(n) > 1})
        )
    if "speedtest" in config:
        speedtest = config["speedtest"]
        if not isinstance(speedtest, dict):
            errors.append("speedtest must be a mapping/object.")
        else:
            if not isinstance(speedtest.get("enabled", False), bool):
                errors.append("speedtest.enabled must be true or false.")
            interval = speedtest.get("interval", SPEEDTEST_DEFAULT_INTERVAL_SECONDS)
            if isinstance(interval, bool) or not isinstance(interval, int) or interval <= 0:
                errors.append("speedtest.interval must be a positive integer (seconds).")

    if errors:
        for err in errors:
            logger.error(f"CONFIG ERROR: {err}")
        raise ValueError("Config validation failed. See errors above.")


def load_config():
    """Load and validate config file"""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f)
            validate_config(config)
            logger.info(f"Loaded config from {CONFIG_FILE}")
            return config
    except Exception as e:
        logger.exception(f"Failed to load or validate config: {e}")
        raise


# --- DNS probe ---
def probe_dns(server_addr, query, qtype):
    """Resolve a DNS query, timing out after 5 seconds"""
    resolver = dns.resolver.Resolver(configure=False)
    resolver.nameservers = [server_addr]
    try:
        start = time.time()
        resolver.resolve(query, qtype, lifetime=5)
        duration = time.time() - start
        logger.debug(f"Success: {query} ({qtype}) via {server_addr} in {duration:.3f}s")
        return duration, False  # False = not failed
    except Exception as e:
        logger.warning(f"DNS probe failed: {query} ({qtype}) via {server_addr}: {e}")
        return None, True  # True = failed


def probe_ping(address: str) -> icmplib.Host:
    """Send PING_COUNT unprivileged ICMP echo requests; raises icmplib.ICMPLibError on failure"""
    return icmplib.ping(
        address,
        count=PING_COUNT,
        interval=PING_INTERVAL_SECONDS,
        timeout=PING_TIMEOUT_SECONDS,
        privileged=False,
    )


def run_speedtest() -> dict:
    """Run the Ookla speedtest CLI once and return its parsed JSON result"""
    completed = subprocess.run(
        ["speedtest", "--accept-license", "--accept-gdpr", "--format=json"],
        capture_output=True,
        text=True,
        check=True,
        timeout=SPEEDTEST_TIMEOUT_SECONDS,
    )
    return json.loads(completed.stdout)


class DNSTraceExporter:
    def __init__(self, config):
        self.config = config
        self.reload_config()
        self.metrics = {
            "latency": Gauge(
                "dns_trace_latency_seconds",
                "DNS Query Latency per Hop",
                ["query_name", "query_type", "hop", "hop_index"],
            ),
            "chain_latency": Gauge(
                "dns_trace_chain_latency_seconds",
                "Total DNS Query Chain Latency",
                ["query_name", "query_type"],
            ),
            "entrypoint_latency": Gauge(
                "dns_trace_entrypoint_latency_seconds",
                "DNS Query Entrypoint Latency",
                ["query_name", "query_type", "entrypoint"],
            ),
            "probe_failed_total": Counter(
                "dns_trace_probe_failed_total",
                "Total failed DNS probes per Hop",
                ["query_name", "query_type", "hop", "hop_index"],
            ),
            "entrypoint_probe_failed_total": Counter(
                "dns_trace_entrypoint_probe_failed_total",
                "Total failed DNS probes per Entrypoint",
                ["query_name", "query_type", "entrypoint"],
            ),
            "ping_rtt": Gauge(
                "internet_ping_rtt_seconds",
                "Average ICMP round-trip time to target",
                ["target"],
            ),
            "ping_jitter": Gauge(
                "internet_ping_jitter_seconds",
                "ICMP round-trip time jitter to target",
                ["target"],
            ),
            "ping_packet_loss": Gauge(
                "internet_ping_packet_loss_ratio",
                "Fraction of ICMP packets lost to target (0 to 1)",
                ["target"],
            ),
            "ping_failed_total": Counter(
                "internet_ping_failed_total",
                "Total ping attempts that errored (DNS failure, no socket permission, etc.)",
                ["target"],
            ),
            "speedtest_download": Gauge(
                "internet_speedtest_download_bits_per_second",
                "Speedtest download throughput",
            ),
            "speedtest_upload": Gauge(
                "internet_speedtest_upload_bits_per_second",
                "Speedtest upload throughput",
            ),
            "speedtest_ping": Gauge(
                "internet_speedtest_ping_seconds",
                "Speedtest idle latency",
            ),
            "speedtest_jitter": Gauge(
                "internet_speedtest_jitter_seconds",
                "Speedtest idle jitter",
            ),
            "speedtest_packet_loss": Gauge(
                "internet_speedtest_packet_loss_ratio",
                "Speedtest packet loss as a fraction (0 to 1), when the server reports it",
            ),
            "speedtest_last_success": Gauge(
                "internet_speedtest_last_success_timestamp_seconds",
                "Unix time of the last successful speedtest",
            ),
            "speedtest_failed_total": Counter(
                "internet_speedtest_failed_total",
                "Total failed speedtest runs",
            ),
        }
        max_threads = max(4, len(self.queries) * len(self.servers))
        self.executor = ThreadPoolExecutor(max_workers=max_threads)

    def reload_config(self):
        self.interval = int(self.config.get("interval", 30))
        self.listen_port = int(self.config.get("listen_port", 9115))
        self.servers = self.config["servers"]
        self.queries = self.config["queries"]
        self.entrypoints = self.config.get("entrypoints", [])
        self.ping_targets = self.config.get("ping_targets", [])
        speedtest_config = self.config.get("speedtest", {})
        self.speedtest_enabled = speedtest_config.get("enabled", False)
        self.speedtest_interval = speedtest_config.get(
            "interval", SPEEDTEST_DEFAULT_INTERVAL_SECONDS
        )

    def probe_chain(self, query):
        # Probe all hops for a single query, in parallel
        futures = []
        results = {}
        for idx, server in enumerate(self.servers):
            future = self.executor.submit(
                probe_dns, server["address"], query["name"], query["type"]
            )
            futures.append((idx, server, future))
        chain_total = 0.0
        for idx, server, fut in futures:
            latency, failed = fut.result()
            label_args = dict(
                query_name=query["name"],
                query_type=query["type"],
                hop=server["name"],
                hop_index=str(idx),
            )
            if not failed and latency is not None:
                self.metrics["latency"].labels(**label_args).set(latency)
                results[(server["name"], idx)] = latency
                chain_total += latency
            else:
                self.metrics["probe_failed_total"].labels(**label_args).inc()
                logger.debug(
                    f"Probe failure counted: {query['name']} ({query['type']}) via {server['name']}"
                )
        # Set total chain latency (only sum of successful hops)
        self.metrics["chain_latency"].labels(
            query_name=query["name"], query_type=query["type"]
        ).set(chain_total)
        logger.info(
            f"Chain: {query['name']} ({query['type']}): total {chain_total:.3f}s | hops: {[f'{self.servers[i]['name']}:{l:.3f}s' for (n, i), l in results.items()]}"
        )

    def probe_entrypoints(self, query):
        for entry in self.entrypoints:
            latency, failed = probe_dns(entry["address"], query["name"], query["type"])
            label_args = dict(
                query_name=query["name"],
                query_type=query["type"],
                entrypoint=entry["name"],
            )
            if not failed and latency is not None:
                self.metrics["entrypoint_latency"].labels(**label_args).set(latency)
                logger.info(
                    f"Entrypoint: {query['name']} ({query['type']}): {entry['name']} {latency:.3f}s"
                )
            else:
                self.metrics["entrypoint_probe_failed_total"].labels(**label_args).inc()
                logger.debug(
                    f"Entrypoint probe failure counted: {query['name']} ({query['type']}) via {entry['name']}"
                )

    def probe_ping_target(self, target: dict) -> None:
        """Ping one target and record RTT, jitter and packet loss (NaN when unavailable)"""
        name = target["name"]
        rtt = self.metrics["ping_rtt"].labels(target=name)
        jitter = self.metrics["ping_jitter"].labels(target=name)
        packet_loss = self.metrics["ping_packet_loss"].labels(target=name)
        try:
            host = probe_ping(target["address"])
        except icmplib.ICMPLibError as e:
            logger.warning(f"Ping failed: {name} ({target['address']}): {e}")
            self.metrics["ping_failed_total"].labels(target=name).inc()
            # NaN so a failed probe never leaves the previous reading looking current
            rtt.set(math.nan)
            jitter.set(math.nan)
            packet_loss.set(math.nan)
            return
        packet_loss.set(host.packet_loss)
        rtt.set(host.avg_rtt / 1000 if host.is_alive else math.nan)
        jitter.set(host.jitter / 1000 if host.is_alive else math.nan)
        logger.info(
            f"Ping: {name}: rtt {host.avg_rtt:.1f}ms "
            f"jitter {host.jitter:.1f}ms loss {host.packet_loss:.0%}"
        )

    def record_speedtest(self, result: dict) -> None:
        """Set speedtest gauges from Ookla CLI JSON (bandwidth is bytes/s, latency in ms)"""
        # Read every field before touching a gauge so a malformed result cannot leave mixed readings
        download = result["download"]["bandwidth"] * 8
        upload = result["upload"]["bandwidth"] * 8
        ping = result["ping"]["latency"] / 1000
        jitter = result["ping"]["jitter"] / 1000
        # Ookla omits packetLoss (or returns null) when the server cannot measure it
        packet_loss = result.get("packetLoss")
        packet_loss_ratio = math.nan if packet_loss is None else packet_loss / 100
        self.metrics["speedtest_download"].set(download)
        self.metrics["speedtest_upload"].set(upload)
        self.metrics["speedtest_ping"].set(ping)
        self.metrics["speedtest_jitter"].set(jitter)
        self.metrics["speedtest_packet_loss"].set(packet_loss_ratio)
        self.metrics["speedtest_last_success"].set_to_current_time()

    def speedtest_loop(self) -> None:
        """Run a speedtest every speedtest_interval seconds, counting failures"""
        next_run = time.monotonic()
        while True:
            try:
                result = run_speedtest()
                self.record_speedtest(result)
                logger.info(
                    f"Speedtest: down {result['download']['bandwidth'] * 8 / 1e6:.1f} Mbit/s "
                    f"up {result['upload']['bandwidth'] * 8 / 1e6:.1f} Mbit/s "
                    f"ping {result['ping']['latency']:.1f}ms"
                )
            except (
                OSError,
                subprocess.SubprocessError,
                json.JSONDecodeError,
                KeyError,
                TypeError,
            ) as e:
                stderr = getattr(e, "stderr", None)
                logger.error(
                    f"Speedtest failed: {e}" + (f" | stderr: {stderr.strip()}" if stderr else "")
                )
                self.metrics["speedtest_failed_total"].inc()
            # Schedule from the start time so test duration does not stretch the interval
            next_run += self.speedtest_interval
            time.sleep(max(0.0, next_run - time.monotonic()))

    def run_probe(self):
        logger.info("Starting probe round.")
        futures = []
        for query in self.queries:
            # Each query chain is independent, so can be parallelized too
            fut = self.executor.submit(self.probe_chain, query)
            futures.append(fut)
            self.probe_entrypoints(query)
        # Pings run alongside the DNS chains so they do not lengthen the round
        futures.extend(
            self.executor.submit(self.probe_ping_target, target) for target in self.ping_targets
        )
        # Wait for all chains and pings; result() re-raises anything unexpected
        for fut in as_completed(futures):
            fut.result()
        logger.info("Probe round complete.")

    def loop(self):
        while True:
            try:
                self.run_probe()
            except Exception:
                logger.exception("Error during probe round:")
            time.sleep(self.interval)


def main():
    config = load_config()
    exporter = DNSTraceExporter(config)
    start_http_server(exporter.listen_port)
    logger.info(f"Exporter running, metrics at :{exporter.listen_port}/metrics")
    if exporter.speedtest_enabled:
        threading.Thread(target=exporter.speedtest_loop, daemon=True).start()
    t = threading.Thread(target=exporter.loop)
    t.start()
    t.join()


if __name__ == "__main__":
    main()
