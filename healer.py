#!/usr/bin/env python3
"""
healer.py — Container Auto-Healing Daemon
==========================================
Watches every service in a docker-compose project and restarts any container
that becomes unhealthy, crashes, gets OOM-killed, or disappears entirely.

Because the services are built FROM scratch (zero-byte base image with no
shell or tools), Docker's built-in HEALTHCHECK cannot run inside them.
This script replaces it by polling each service's /health endpoint over HTTP
directly from the host.

Usage:
    python healer.py [OPTIONS]

Options:
    -p, --project       Docker Compose project name  (default: auto-heal)
    -i, --interval      Poll interval in seconds     (default: 5)
    -r, --max-retries   Max restart attempts before giving up (default: 5)
    -w, --wait          Seconds to wait after a restart before re-checking (default: 8)
    --health-threshold  Consecutive failures before a container is restarted (default: 3)
    --health-timeout    HTTP timeout in seconds for each /health probe (default: 3)
    -l, --log-file      Path to log file (default: healer.log next to this script)
    -h, --help          Show this help message and exit

Detected failure modes:
    1. /health endpoint returns non-200 OR times out (N consecutive times)
    2. Container exited or dead (any exit code)
    3. OOM-killed  (kernel killed the process for exceeding the memory limit)
    4. Container missing entirely (recreated via compose up -d)
    5. Container paused (un-paused automatically)
"""

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path


# ── Colour helpers ────────────────────────────────────────────────────────────

RESET  = "\033[0m"
RED    = "\033[0;31m"
YELLOW = "\033[1;33m"
GREEN  = "\033[0;32m"
CYAN   = "\033[0;36m"
BOLD   = "\033[1m"

def _colour(code: str, text: str) -> str:
    if sys.stdout.isatty():
        return f"{code}{text}{RESET}"
    return text


# ── Logging ───────────────────────────────────────────────────────────────────

class ColouredFormatter(logging.Formatter):
    LEVEL_COLOURS = {
        logging.DEBUG:    CYAN,
        logging.INFO:     GREEN,
        logging.WARNING:  YELLOW,
        logging.ERROR:    RED,
        logging.CRITICAL: RED + BOLD,
    }

    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)
        if sys.stdout.isatty():
            colour = self.LEVEL_COLOURS.get(record.levelno, "")
            return f"{colour}{msg}{RESET}"
        return msg


def setup_logging(log_file: Path) -> logging.Logger:
    logger = logging.getLogger("healer")
    logger.setLevel(logging.DEBUG)

    fmt = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(ColouredFormatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    logger.addHandler(console)

    log_file.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(log_file)
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    return logger


# ── Shell helpers ─────────────────────────────────────────────────────────────

def run(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Run a command quietly and return the result. Never raises on non-zero."""
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )


def run_streaming(cmd: list[str], cwd: Path, log_file: Path) -> bool:
    """Run a command, streaming output to stdout and the log file. Returns success bool."""
    with open(log_file, "a") as lf:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for line in proc.stdout:  # type: ignore[union-attr]
            print(line, end="")
            lf.write(line)
        proc.wait()
    return proc.returncode == 0


# ── HTTP health probe ─────────────────────────────────────────────────────────

def probe_health(url: str, timeout: float) -> tuple[bool, str]:
    """
    GET the given URL.  Returns (is_healthy, reason_string).

    Healthy = HTTP 200 received within `timeout` seconds.
    Anything else (non-200, connection refused, timeout) = unhealthy.
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status == 200:
                return True, "ok"
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except OSError as exc:
        # Covers ConnectionRefusedError, socket.timeout, URLError, etc.
        return False, str(exc)


# ── Docker helpers ────────────────────────────────────────────────────────────

def detect_compose_cmd() -> list[str]:
    if run(["docker", "compose", "version"]).returncode == 0:
        return ["docker", "compose"]
    if run(["docker-compose", "version"]).returncode == 0:
        return ["docker-compose"]
    raise RuntimeError(
        "Neither 'docker compose' (v2) nor 'docker-compose' (v1) was found."
    )


def docker_inspect(container_name: str) -> dict | None:
    result = run(["docker", "inspect", container_name])
    if result.returncode != 0 or not result.stdout.strip():
        return None
    data = json.loads(result.stdout)
    return data[0] if data else None


def get_services(compose_cmd: list[str], project_dir: Path) -> list[str]:
    result = run(compose_cmd + ["config", "--services"], cwd=project_dir)
    if result.returncode != 0:
        return []
    return [s.strip() for s in result.stdout.splitlines() if s.strip()]


# ── Service configuration ─────────────────────────────────────────────────────

# Maps the compose service name → the host URL for its /health endpoint.
# Edit this if you change port mappings in docker-compose.yml.
SERVICE_HEALTH_URLS: dict[str, str] = {
    "service-alpha": "http://localhost:8080/health",
    "service-beta":  "http://localhost:8081/health",
}


# ── Per-service state ─────────────────────────────────────────────────────────

@dataclass
class ServiceState:
    name: str
    # Restart tracking
    restart_count: int     = 0
    last_restart_ts: float = 0.0
    # HTTP health-probe failure streak (replicates Docker's "retries" logic)
    consecutive_failures: int = 0


# ── Core healer ───────────────────────────────────────────────────────────────

class Healer:
    def __init__(
        self,
        project_dir: Path,
        compose_cmd: list[str],
        interval: int,
        max_retries: int,
        wait_after_restart: int,
        health_threshold: int,
        health_timeout: float,
        log_file: Path,
        logger: logging.Logger,
    ) -> None:
        self.project_dir        = project_dir
        self.compose_cmd        = compose_cmd
        self.interval           = interval
        self.max_retries        = max_retries
        self.wait_after_restart = wait_after_restart
        self.health_threshold   = health_threshold
        self.health_timeout     = health_timeout
        self.log_file           = log_file
        self.log                = logger
        self.states: dict[str, ServiceState] = {}

    # ── Restart ───────────────────────────────────────────────────────────────

    def restart_container(self, name: str, reason: str) -> None:
        state = self.states.setdefault(name, ServiceState(name))

        backoff = self.wait_after_restart * (state.restart_count + 1)
        elapsed = time.time() - state.last_restart_ts
        if elapsed < backoff:
            remaining = int(backoff - elapsed)
            self.log.warning(
                f"[{name}] back-off: {remaining}s remaining before next restart"
            )
            return

        if state.restart_count >= self.max_retries:
            self.log.error(
                f"[{name}] GAVE UP after {self.max_retries} restarts — "
                "manual intervention required"
            )
            return

        state.restart_count        += 1
        state.last_restart_ts       = time.time()
        state.consecutive_failures  = 0

        self.log.warning(
            f"[{name}] RESTARTING "
            f"(attempt {state.restart_count}/{self.max_retries}) — reason: {reason}"
        )

        ok = run_streaming(
            self.compose_cmd + ["restart", name],
            cwd=self.project_dir,
            log_file=self.log_file,
        )
        if not ok:
            self.log.error(f"[{name}] 'compose restart' failed — trying 'compose up -d'")
            ok = run_streaming(
                self.compose_cmd + ["up", "-d", name],
                cwd=self.project_dir,
                log_file=self.log_file,
            )
            if not ok:
                self.log.error(
                    f"[{name}] 'compose up -d' also failed — container may be broken"
                )

        self.log.info(
            f"[{name}] restart issued; sleeping {self.wait_after_restart}s "
            "for stabilisation"
        )
        time.sleep(self.wait_after_restart)

    # ── HTTP health probe ─────────────────────────────────────────────────────

    def check_http_health(self, name: str) -> bool:
        """
        Poll the service's /health endpoint from the host.
        Maintains a consecutive-failure streak; triggers a restart only after
        `health_threshold` consecutive failures (mirrors Docker's `retries`).

        Returns True if the service is currently considered healthy.
        """
        state = self.states.setdefault(name, ServiceState(name))
        url   = SERVICE_HEALTH_URLS.get(name)

        if not url:
            return True  # no URL configured — skip HTTP check

        healthy, reason = probe_health(url, self.health_timeout)

        if healthy:
            if state.consecutive_failures > 0:
                self.log.info(
                    f"[{name}] /health probe recovered "
                    f"(was failing for {state.consecutive_failures} consecutive poll(s))"
                )
            state.consecutive_failures = 0
            return True

        state.consecutive_failures += 1
        self.log.warning(
            f"[{name}] /health probe FAILED "
            f"({state.consecutive_failures}/{self.health_threshold}): {reason}"
        )

        if state.consecutive_failures >= self.health_threshold:
            self.log.warning(f"[{name}] threshold reached — triggering restart")
            self.restart_container(name, f"unhealthy (/health: {reason})")

        return False

    # ── Per-container check ───────────────────────────────────────────────────

    def check_container(self, name: str) -> None:
        info = docker_inspect(name)

        # ── Container missing ─────────────────────────────────────────────────
        if info is None:
            self.log.warning(f"[{name}] container NOT FOUND — recreating via compose")
            ok = run_streaming(
                self.compose_cmd + ["up", "-d", name],
                cwd=self.project_dir,
                log_file=self.log_file,
            )
            if not ok:
                self.log.error(f"[{name}] failed to recreate")
            return

        state_block = info.get("State", {})
        status      = state_block.get("Status", "unknown")
        oom_killed  = state_block.get("OOMKilled", False)
        paused      = state_block.get("Paused", False)
        exit_code   = state_block.get("ExitCode", 0)

        # ── OOM-killed ────────────────────────────────────────────────────────
        if oom_killed:
            self.log.error(f"[{name}] OOM-KILLED (out of memory) — restarting")
            self.restart_container(name, "OOM-killed")
            return

        # ── Paused ────────────────────────────────────────────────────────────
        if paused:
            self.log.warning(f"[{name}] PAUSED — unpausing")
            result = run(["docker", "unpause", name])
            if result.returncode != 0:
                self.log.error(f"[{name}] failed to unpause: {result.stderr.strip()}")
            return

        # ── Exited / crashed ──────────────────────────────────────────────────
        if status in ("exited", "dead"):
            self.log.error(f"[{name}] EXITED (code={exit_code}) — restarting")
            self.restart_container(name, f"exited (code={exit_code})")
            return

        # ── Container is running — probe /health from the host ────────────────
        # Replaces Docker's built-in HEALTHCHECK (which needs a shell inside
        # the container and cannot work with FROM scratch images).
        http_ok = self.check_http_health(name)

        if http_ok:
            svc_state = self.states.get(name)
            if svc_state and svc_state.restart_count > 0:
                self.log.info(f"[{name}] recovered — resetting restart counter")
                svc_state.restart_count = 0
            self.log.info(f"[{name}] OK  (status={status})")

    # ── Main loop ─────────────────────────────────────────────────────────────

    def run(self) -> None:
        self.log.info("═" * 52)
        self.log.info(" Auto-Healer starting")
        self.log.info(f"  Project dir      : {self.project_dir}")
        self.log.info(f"  Compose cmd      : {' '.join(self.compose_cmd)}")
        self.log.info(f"  Poll interval    : {self.interval}s")
        self.log.info(f"  Max retries      : {self.max_retries}")
        self.log.info(f"  Health threshold : {self.health_threshold} consecutive failures")
        self.log.info(f"  Health timeout   : {self.health_timeout}s per probe")
        self.log.info(f"  Log file         : {self.log_file}")
        self.log.info("═" * 52)
        self.log.info("Entering watch loop (Ctrl-C to stop)")

        def _shutdown(signum, frame):
            self.log.info("Healer stopped (received signal)")
            sys.exit(0)

        signal.signal(signal.SIGINT,  _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)

        while True:
            services = get_services(self.compose_cmd, self.project_dir)
            if not services:
                self.log.warning("No services found in compose file — is the stack up?")
            else:
                for svc in services:
                    self.check_container(svc)
            print()
            time.sleep(self.interval)


# ── CLI ───────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-p", "--project",
        default=os.environ.get("COMPOSE_PROJECT_NAME", "auto-heal"),
        help="Docker Compose project name (default: auto-heal)")
    parser.add_argument("-i", "--interval", type=int, default=5,
        help="Poll interval in seconds (default: 5)")
    parser.add_argument("-r", "--max-retries", type=int, default=5,
        help="Max restart attempts before giving up (default: 5)")
    parser.add_argument("-w", "--wait", type=int, default=8,
        help="Seconds to wait after a restart before re-checking (default: 8)")
    parser.add_argument("--health-threshold", type=int, default=3,
        help="Consecutive /health failures before restarting (default: 3)")
    parser.add_argument("--health-timeout", type=float, default=3.0,
        help="HTTP timeout in seconds for each /health probe (default: 3)")
    parser.add_argument("-l", "--log-file",
        default=str(Path(__file__).parent / "healer.log"),
        help="Path to log file (default: healer.log next to this script)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    project_dir = Path(__file__).parent.resolve()
    log_file    = Path(args.log_file).resolve()
    logger      = setup_logging(log_file)

    result = run(["docker", "info"])
    if result.returncode != 0:
        logger.error("Cannot reach Docker daemon — is Docker running?")
        sys.exit(1)

    try:
        compose_cmd = detect_compose_cmd()
    except RuntimeError as exc:
        logger.error(str(exc))
        sys.exit(1)

    healer = Healer(
        project_dir        = project_dir,
        compose_cmd        = compose_cmd,
        interval           = args.interval,
        max_retries        = args.max_retries,
        wait_after_restart = args.wait,
        health_threshold   = args.health_threshold,
        health_timeout     = args.health_timeout,
        log_file           = log_file,
        logger             = logger,
    )
    healer.run()


if __name__ == "__main__":
    main()