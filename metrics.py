"""Prometheus text output for monitor.py. Counters start at zero when the process starts."""
import threading
from collections import Counter
from typing import Dict, List

HELP = {
    "target_up": ("gauge", "1 if the last check succeeded, 0 if it failed. Absent before the first check."),
    "target_rtt_ms": ("gauge", "Round-trip time of the last check. Absent while the target is down."),
    "probe_healthy": ("gauge", "1 while checks are running and being saved. Same test as /health."),
    "probe_errors_total": ("counter", "Checks that failed, or whose result could not be saved."),
    "alerts_fired_total": ("counter", "Outage alerts sent."),
    "alerts_deduped_total": ("counter", "Failed checks that sent no alert: already reported, or in the cooldown."),
}
COUNTERS = [name for name, (kind, _) in HELP.items() if kind == "counter"]

_lock = threading.Lock()
_counts: Dict[str, Counter] = {name: Counter() for name in COUNTERS}


def count(name: str, target: str) -> None:
    with _lock:
        _counts[name][target] += 1


def reset() -> None:
    with _lock:
        for counter in _counts.values():
            counter.clear()


def _label(value: str) -> str:
    return value.replace("\\", r"\\").replace('"', r"\"").replace("\n", r"\n")


def render(rows: List[dict], probe_healthy: bool) -> str:
    """Format the current state. Every target gets every counter, so rate() works from the first scrape."""
    with _lock:
        counts = {name: dict(counter) for name, counter in _counts.items()}
    samples = {
        "target_up": {r["name"]: int(r["status"] == "UP") for r in rows if r["status"] != "UNKNOWN"},
        "target_rtt_ms": {r["name"]: r["last_rtt_ms"] for r in rows if r["last_rtt_ms"] is not None},
        **{name: {r["name"]: counts[name].get(r["name"], 0) for r in rows} for name in COUNTERS},
    }
    lines = []
    for name, (kind, text) in HELP.items():
        lines += [f"# HELP {name} {text}", f"# TYPE {name} {kind}"]
        if name == "probe_healthy":
            lines.append(f"{name} {int(probe_healthy)}")
        else:
            lines += [f'{name}{{target="{_label(target)}"}} {value}' for target, value in samples[name].items()]
    return "\n".join(lines) + "\n"
