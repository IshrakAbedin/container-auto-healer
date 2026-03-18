#!/usr/bin/env python3
"""
chaos.py — Trigger failure scenarios on the running services
=============================================================
A command-line tool for injecting failures into service-alpha and service-beta
so you can observe the auto-healer responding in real time.

Usage:
    python chaos.py <service> <scenario>

Services:
    alpha       — target service-alpha (:8080)
    beta        — target service-beta  (:8081)
    all         — target both services

Scenarios:
    unhealthy   — flip /health to return 503  → healer detects & restarts
    crash       — call os.Exit(1) inside the container → healer detects exited
    oom         — allocate RAM until OOM-killed by the kernel → healer detects
    cpu         — start a 30-second CPU busy-loop → health probe times out
    hang        — freeze the HTTP handler for 120 s → health probe times out
    recover     — manually restore the health flag (no restart needed)
    status      — print live status from both the service API and docker inspect

Examples:
    python chaos.py alpha unhealthy
    python chaos.py beta crash
    python chaos.py alpha oom
    python chaos.py all status
"""

import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass


# ── Colour helpers ────────────────────────────────────────────────────────────

RESET  = "\033[0m"
RED    = "\033[0;31m"
YELLOW = "\033[1;33m"
GREEN  = "\033[0;32m"
CYAN   = "\033[0;36m"
BOLD   = "\033[1m"

def c(code: str, text: str) -> str:
    """Return coloured text only when writing to a real terminal."""
    return f"{code}{text}{RESET}" if sys.stdout.isatty() else text


# ── Service registry ──────────────────────────────────────────────────────────

@dataclass
class Service:
    name: str        # docker container name
    url:  str        # base URL for HTTP requests


SERVICES: dict[str, Service] = {
    "alpha": Service("service-alpha", "http://localhost:8080"),
    "beta":  Service("service-beta",  "http://localhost:8081"),
}


# ── HTTP helper ───────────────────────────────────────────────────────────────

def http_get(url: str, timeout: float = 5.0) -> tuple[int, str]:
    """
    Perform a GET request.
    Returns (status_code, body_text).
    Returns (-1, error_message) on network / timeout error.
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        # Still read the body — the service may return JSON with an error detail
        body = exc.read().decode() if exc.fp else ""
        return exc.code, body
    except Exception as exc:
        return -1, str(exc)


# ── Docker inspect helper ─────────────────────────────────────────────────────

def docker_inspect_summary(container_name: str) -> str:
    """
    Run `docker inspect` and return a one-line summary of the container state,
    or a friendly error string if the container is not found.
    """
    result = subprocess.run(
        ["docker", "inspect", container_name],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return "(container not found)"

    try:
        data  = json.loads(result.stdout)[0]
        state = data.get("State", {})
        health = state.get("Health", {}) or {}
        parts = [
            f"Status={state.get('Status', '?')}",
            f"OOMKilled={state.get('OOMKilled', False)}",
            f"Health={health.get('Status', 'none')}",
            f"ExitCode={state.get('ExitCode', '?')}",
        ]
        return "  ".join(parts)
    except (json.JSONDecodeError, IndexError, KeyError) as exc:
        return f"(could not parse inspect output: {exc})"


# ── Scenario implementations ──────────────────────────────────────────────────

def trigger(svc: Service, endpoint: str, label: str) -> None:
    """Call a chaos endpoint and print the response."""
    url = f"{svc.url}{endpoint}"
    print(c(CYAN, f"→ [{svc.name}] {label}"))
    status, body = http_get(url)
    if status == -1:
        print(c(RED, f"  ✗ No response: {body}"))
    else:
        print(f"  HTTP {status}: {body.strip()}")


def show_status(svc: Service) -> None:
    """Print the live status from the /status endpoint + docker inspect."""
    print(c(BOLD, f"\n── {svc.name} {'─' * (44 - len(svc.name))}"))

    # Service API status
    print(c(GREEN, "  [/status endpoint]"))
    status_code, body = http_get(f"{svc.url}/status")
    if status_code == -1:
        print(c(RED, "    (service unreachable)"))
    else:
        try:
            parsed = json.loads(body)
            for key, value in parsed.items():
                print(f"    {key:20s}: {value}")
        except json.JSONDecodeError:
            print(f"    {body.strip()}")

    # Docker state
    print(c(GREEN, "  [docker inspect]"))
    print(f"    {docker_inspect_summary(svc.name)}")
    print()


def run_scenario(svc: Service, scenario: str) -> None:
    """Dispatch a scenario to the correct handler for the given service."""
    match scenario:
        case "unhealthy":
            trigger(svc, "/chaos/unhealthy",
                    "Triggering UNHEALTHY health probe (health → 503)")

        case "crash":
            trigger(svc, "/chaos/crash",
                    "Triggering CRASH (os.Exit(1) — container will exit)")

        case "oom":
            trigger(svc, "/chaos/oom",
                    "Triggering OOM bomb (allocating RAM until kernel kills process)")

        case "cpu":
            trigger(svc, "/chaos/cpu-spike",
                    "Triggering CPU SPIKE (busy-loop for 30 s)")

        case "hang":
            # /chaos/hang returns a response immediately ("hang activated...")
            # and then installs the freeze gate for all subsequent /health
            # requests. We use trigger() directly — no thread needed.
            # The old daemon=True thread approach was the bug: the Python
            # process exited before the daemon thread could send the request,
            # so the Go service never received it and freezeCh was never set.
            trigger(svc, "/chaos/hang",
                    "Triggering HANG (/health will now block indefinitely)")

        case "recover":
            trigger(svc, "/chaos/recover",
                    "Manually RECOVERING health flag (no restart needed)")

        case "status":
            show_status(svc)

        case _:
            print(c(RED, f"Unknown scenario: '{scenario}'"))
            print(__doc__)
            sys.exit(1)


# ── CLI ───────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "service",
        choices=["alpha", "beta", "all"],
        help="Which service to target",
    )
    parser.add_argument(
        "scenario",
        choices=["unhealthy", "crash", "oom", "cpu", "hang", "recover", "status"],
        help="Which failure scenario to trigger",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    targets: list[Service]
    if args.service == "all":
        targets = list(SERVICES.values())
    else:
        targets = [SERVICES[args.service]]

    for svc in targets:
        run_scenario(svc, args.scenario)


if __name__ == "__main__":
    main()
