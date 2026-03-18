# Container Auto-Healing System

A production-style demo of Docker container auto-healing using two lightweight
Go services and a Python healer daemon.

> *This project is created using Claude with iterative correction and refinement of
the scripts*

```
<root>/
├── docker-compose.yml        # Stack definition — memory limits, no healthcheck
├── healer.py                 # Auto-healing daemon  ← run this to watch & heal
├── chaos.py                  # Chaos injection tool ← run this to break things
├── service-alpha/            # Go HTTP service on :8080
│   ├── main.go
│   ├── go.mod
│   └── Dockerfile
└── service-beta/             # Go HTTP service on :8081
    ├── main.go
    ├── go.mod
    └── Dockerfile
```

> **Python requirement:** 3.10 or newer (uses `match/case` and built-in type
> hints). No third-party packages needed — only the standard library.

---

## Design: Why No Docker HEALTHCHECK?

Both services are built `FROM scratch` — a completely empty base image with no
shell, no `wget`, no filesystem at all beyond the compiled Go binary. Docker's
built-in `HEALTHCHECK` uses `CMD-SHELL`, which requires `/bin/sh` to exist
inside the container. On a scratch image it simply doesn't, so every probe
would fail immediately and both containers would be permanently `unhealthy`.

The solution: remove `healthcheck` from `docker-compose.yml` entirely and move
health detection into `healer.py`. The healer polls each service's `/health`
endpoint directly over HTTP **from the host**, then applies the same
consecutive-failure threshold that Docker's `retries` field provides. The
result is functionally identical, just implemented one layer up.

---

## Quick Start

You need **three terminals** open at the same time.

**Terminal 1 — build and start the stack**

```bash
docker compose up -d --build
```

Confirm both containers are running (no `healthy`/`unhealthy` label — that is
expected, since there is no Docker HEALTHCHECK):

```bash
docker compose ps
```

Expected output:

```
NAME            STATUS
service-alpha   Up X seconds
service-beta    Up X seconds
```

**Terminal 2 — start the healer**

```bash
python healer.py
```

You should see the startup banner followed by an `OK` line for each service
every 5 s:

```
2026-03-16 12:00:00 [INFO] ════════════════════════════════════════════════════
2026-03-16 12:00:00 [INFO]  Auto-Healer starting
2026-03-16 12:00:00 [INFO]   Project dir      : /path/to/auto-heal
2026-03-16 12:00:00 [INFO]   Compose cmd      : docker compose
2026-03-16 12:00:00 [INFO]   Poll interval    : 5s
2026-03-16 12:00:00 [INFO]   Max retries      : 5
2026-03-16 12:00:00 [INFO]   Health threshold : 3 consecutive failures
2026-03-16 12:00:00 [INFO]   Health timeout   : 3.0s per probe
2026-03-16 12:00:00 [INFO]   Log file         : /path/to/auto-heal/healer.log
2026-03-16 12:00:00 [INFO] ════════════════════════════════════════════════════
2026-03-16 12:00:00 [INFO] Entering watch loop (Ctrl-C to stop)
2026-03-16 12:00:05 [INFO] [service-alpha] OK  (status=running)
2026-03-16 12:00:05 [INFO] [service-beta]  OK  (status=running)
```

**Terminal 3 — inject failures**

```bash
python chaos.py alpha unhealthy
```

Watch Terminal 2 for the healer's response.

---

## Architecture

### The Services

Both `service-alpha` (port **8080**) and `service-beta` (port **8081**) are
identical tiny Go HTTP servers — ~4 MB binary, ~2 MB RAM at idle, built
entirely `FROM scratch`. Each exposes:

| Endpoint               | What it does                                       |
|------------------------|----------------------------------------------------|
| `GET /health`          | Returns `200 OK` or `503` depending on health flag |
| `GET /status`          | JSON snapshot: uptime, goroutines, heap MB, etc.   |
| `GET /chaos/unhealthy` | Flips health flag → `503` (process keeps running)  |
| `GET /chaos/recover`   | Restores health flag → `200`                       |
| `GET /chaos/crash`     | Calls `os.Exit(1)` — process terminates            |
| `GET /chaos/oom`       | Allocates 10 MB every 200 ms until OOM-killed      |
| `GET /chaos/cpu-spike` | Pins sole OS thread via `LockOSThread`; freeze gate blocks `/health` |
| `GET /chaos/hang`      | Installs freeze gate — `/health` blocks until restart               |

### Docker Compose

- No `healthcheck` block — health detection is handled entirely by `healer.py`.
- Memory cap: **64 MB**, swap disabled — OOM fires after ~6 allocations from
  the OOM bomb (roughly 1.2 s).
- `restart: "no"` is intentional — `healer.py` owns all restart decisions,
  giving full control over back-off, retry limits, and logging.

### healer.py — decision flow

Every poll cycle the healer runs this check for each service, in priority order:

```
docker inspect <service>
  │
  ├── container missing?      → compose up -d       (recreate)
  ├── OOMKilled == true?      → compose restart      (OOM recovery)
  ├── Paused == true?         → docker unpause
  ├── Status == exited/dead?  → compose restart      (crash recovery)
  └── Status == running?
        │
        └── GET /health from host
              ├── 200 OK                → log OK
              └── non-200 / timeout
                    ├── failures < threshold  → log WARNING, keep counting
                    └── failures >= threshold → compose restart (health recovery)
```

Additional features:

- **Host-side HTTP health probing** — polls `/health` directly from the host
  using Python's `urllib`, with a configurable per-probe timeout. Works with
  any image, including `FROM scratch`.
- **Consecutive-failure threshold** — a single slow response won't trigger a
  restart. Only after N consecutive failures (default: 3) does the healer act,
  matching Docker's `retries` behaviour.
- **Exponential back-off** — the wait before each successive restart grows as
  `wait_seconds × attempt_number`, preventing restart storms.
- **Max-retry cap** — after `--max-retries` failures the healer logs an error
  and stops trying, requiring manual intervention.
- **Auto-recovery** — once a service is healthy again, both the restart counter
  and the consecutive-failure streak reset to zero.
- **Dual compose support** — detects `docker compose` (v2) or `docker-compose`
  (v1) automatically.
- **Dual logging** — colourised stdout for live watching + plain `healer.log`
  for persistent records.

---

## Failure Scenarios — Step by Step

For each test: trigger the failure in **Terminal 3**, then watch **Terminal 2**
for the healer's response. Run `python chaos.py all status` at any point to
see a live snapshot of both services.

---

### Test 1 — Soft Unhealthy (health flag flipped, process still alive)

**What happens:** The service marks itself sick at the application level —
`/health` starts returning `503` while the process keeps running normally.
`healer.py` polls `/health` every 5 s. After 3 consecutive `503` responses
(≈15 s) it triggers a restart.

```bash
python chaos.py alpha unhealthy
```

**Expected healer output:**

```
[WARNING]  [service-alpha] /health probe FAILED (1/3): HTTP 503
[WARNING]  [service-alpha] /health probe FAILED (2/3): HTTP 503
[WARNING]  [service-alpha] /health probe FAILED (3/3): HTTP 503
[WARNING]  [service-alpha] threshold reached — triggering restart
[WARNING]  [service-alpha] RESTARTING (attempt 1/5) — reason: unhealthy (/health: HTTP 503)
[INFO]     [service-alpha] restart issued; sleeping 8s for stabilisation
[INFO]     [service-alpha] /health probe recovered (was failing for 3 consecutive poll(s))
[INFO]     [service-alpha] OK  (status=running)
[INFO]     [service-alpha] recovered — resetting restart counter
```

**Timeline:** ~15 s to threshold, ~5–10 s to restart and stabilise.

---

### Test 2 — Process Crash (non-zero exit code)

**What happens:** The Go process calls `os.Exit(1)`. The container immediately
transitions to `exited`. The healer catches this via `docker inspect` on the
very next poll — no need to wait for HTTP probes to time out.

```bash
python chaos.py beta crash
```

**Expected healer output:**

```
[ERROR]    [service-beta] EXITED (code=1) — restarting
[WARNING]  [service-beta] RESTARTING (attempt 1/5) — reason: exited (code=1)
[INFO]     [service-beta] restart issued; sleeping 8s for stabilisation
[INFO]     [service-beta] OK  (status=running)
```

**Timeline:** ≤5 s to detection (next poll cycle).

---

### Test 3 — OOM Kill (out-of-memory)

**What happens:** The service allocates 10 MB every 200 ms, touching every
byte so the kernel cannot defer the mapping. Once RSS exceeds the 64 MB
container limit the kernel OOM-killer fires `SIGKILL` (exit code 137). The
healer inspects `OOMKilled` before checking exit status, so the restart reason
is always unambiguous.

```bash
python chaos.py alpha oom
```

**Expected healer output:**

```
[ERROR]    [service-alpha] OOM-KILLED (out of memory) — restarting
[WARNING]  [service-alpha] RESTARTING (attempt 1/5) — reason: OOM-killed
[INFO]     [service-alpha] restart issued; sleeping 8s for stabilisation
[INFO]     [service-alpha] OK  (status=running)
```

**Timeline:** ~1–2 s to OOM kill, ≤5 s to detection.

> **Note:** `OOMKilled` is cleared once the container is restarted. If the
> healer misses that window, it falls back to the `exited` check — a dead
> container will always be restarted regardless of what killed it.

---

### Test 4 — CPU Spike (OS thread starvation via `LockOSThread`)

**What happens:** The service runs with `GOMAXPROCS(1)`, meaning Go is restricted
to a single OS thread for scheduling goroutines. When `/chaos/cpu-spike` is
called, it installs the freeze gate (so `/health` goroutines block immediately)
and launches a goroutine that calls `runtime.LockOSThread()` before entering a
30-second busy-loop. With the sole OS thread pinned to the spin-loop and all
`/health` goroutines parked on the freeze channel, the HTTP server cannot write
any response. The healer's probe times out on every poll until the 30 seconds
elapse or the container is restarted.

> **Why `GOMAXPROCS(1)`?** Without it, Go freely spawns extra OS threads beyond
> `GOMAXPROCS` to service the TCP accept loop. `LockOSThread` alone only pins
> one goroutine to one thread — the runtime creates a fresh thread for the next
> incoming connection, so `/health` stays reachable. `GOMAXPROCS(1)` removes
> that escape hatch by capping the scheduler to a single thread.

```bash
python chaos.py alpha cpu
```

**Expected healer output:**

```
[WARNING]  [service-alpha] /health probe FAILED (1/3): timed out
[WARNING]  [service-alpha] /health probe FAILED (2/3): timed out
[WARNING]  [service-alpha] /health probe FAILED (3/3): timed out
[WARNING]  [service-alpha] threshold reached — triggering restart
[WARNING]  [service-alpha] RESTARTING (attempt 1/5) — reason: unhealthy (/health: timed out)
[INFO]     [service-alpha] restart issued; sleeping 8s for stabilisation
[INFO]     [service-alpha] OK  (status=running)
```

**Timeline:** Up to 15 s for 3 probe failures (3 polls × 5 s interval).

---

### Test 5 — Hang (freeze gate blocks `/health` indefinitely)

**What happens:** `/chaos/hang` installs a mutex-protected freeze channel
(`freezeCh`) that the `/health` handler blocks on. There is no auto-lift —
the channel stays installed until the container is restarted, at which point
the in-memory state is wiped. Every `/health` probe the healer sends times
out, and after 3 consecutive timeouts the healer restarts the container.

> **Why a mutex-protected channel rather than a plain global?** A plain global
> channel has a race window: a goroutine that entered the `/health` handler
> before the channel was set reads `nil` and proceeds to return 200 normally.
> Wrapping the pointer in a `sync.RWMutex` ensures the channel is fully visible
> to all goroutines the instant it is assigned — no request can slip through.

> **Why not `SIGSTOP`?** `syscall.Kill(os.Getpid(), SIGSTOP)` is unreliable
> inside Docker containers. Go delivers signals to individual OS threads, not
> the whole process, and the behaviour is non-deterministic across container
> runtimes and kernel versions. In testing, the signal was silently dropped —
> the process kept running and `/health` stayed responsive.

```bash
python chaos.py beta hang
```

**Expected healer output:**

```
[WARNING]  [service-beta] /health probe FAILED (1/3): timed out
[WARNING]  [service-beta] /health probe FAILED (2/3): timed out
[WARNING]  [service-beta] /health probe FAILED (3/3): timed out
[WARNING]  [service-beta] threshold reached — triggering restart
[WARNING]  [service-beta] RESTARTING (attempt 1/5) — reason: unhealthy (/health: timed out)
[INFO]     [service-beta] restart issued; sleeping 8s for stabilisation
[INFO]     [service-beta] OK  (status=running)
```

**Timeline:** Up to 15 s for 3 probe failures.

---

### Test 6 — Both Services at Once

Trigger the same failure on both services simultaneously to confirm the healer
handles them without interference:

```bash
python chaos.py all crash
```

The healer iterates services sequentially per poll cycle, so you will see
`service-alpha` restarted first, then `service-beta`, both within the same
or adjacent cycles.

---

### Test 7 — Back-off and Retry Cap

Tests the healer's protection against restart storms. Repeatedly crash a
service before it can fully stabilise:

```bash
python chaos.py alpha crash
sleep 3
python chaos.py alpha crash
sleep 3
python chaos.py alpha crash
```

**Expected healer output** (note the growing back-off gap):

```
[WARNING]  [service-alpha] RESTARTING (attempt 1/5) — reason: exited (code=1)
[INFO]     [service-alpha] restart issued; sleeping 8s for stabilisation
...
[WARNING]  [service-alpha] RESTARTING (attempt 2/5) — reason: exited (code=1)
[INFO]     [service-alpha] restart issued; sleeping 8s for stabilisation
...
[WARNING]  [service-alpha] back-off: 14s remaining before next restart
```

After 5 attempts:

```
[ERROR]    [service-alpha] GAVE UP after 5 restarts — manual intervention required
```

To reset, manually restart the service. Once the healer observes a clean poll
cycle it resets the counter automatically:

```bash
docker compose restart service-alpha
```

---

### Test 8 — Manual Recovery (no restart triggered)

Confirms the healer does not restart a container that heals itself within the
threshold window. The threshold is 3 polls × 5 s = 15 s. Recover before that
elapses:

```bash
python chaos.py alpha unhealthy
sleep 8                          # 2 failed polls — still under the threshold
python chaos.py alpha recover
```

**Expected healer output:**

```
[WARNING]  [service-alpha] /health probe FAILED (1/3): HTTP 503
[WARNING]  [service-alpha] /health probe FAILED (2/3): HTTP 503
[INFO]     [service-alpha] /health probe recovered (was failing for 2 consecutive poll(s))
[INFO]     [service-alpha] OK  (status=running)
```

No restart is issued — the failure streak is cleared before the threshold is
reached.

---

### Test 9 — Live Status Snapshot

Check the real-time state of both services at any point:

```bash
python chaos.py all status
```

Example output:

```
── service-alpha ────────────────────────────────
  [/status endpoint]
    service              : service-alpha
    uptime               : 4m32s
    requests             : 12
    healthy              : True
    goroutines           : 4
    heap_alloc_mb        : 0
  [docker inspect]
    Status=running  OOMKilled=False  Health=none  ExitCode=0

── service-beta ─────────────────────────────────
  [/status endpoint]
    service              : service-beta
    uptime               : 4m32s
    requests             : 8
    healthy              : True
    goroutines           : 4
    heap_alloc_mb        : 0
  [docker inspect]
    Status=running  OOMKilled=False  Health=none  ExitCode=0
```

> `Health=none` is expected — it means no Docker-native `HEALTHCHECK` is
> configured, which is correct for scratch images. The healer manages health
> detection independently.

---

## Healer Configuration Reference

```
python healer.py --help

  -p, --project           Compose project name             (default: auto-heal)
  -i, --interval          Poll interval in seconds         (default: 5)
  -r, --max-retries       Max restart attempts              (default: 5)
  -w, --wait              Post-restart stabilisation wait   (default: 8)
  --health-threshold      Consecutive /health failures
                          before a restart is triggered     (default: 3)
  --health-timeout        HTTP timeout per /health probe    (default: 3.0)
  -l, --log-file          Path to log file
```

**Faster polling for demos:**

```bash
python healer.py --interval 3 --wait 5 --health-threshold 2
```

**More conservative settings for production-like behaviour:**

```bash
python healer.py --interval 10 --max-retries 3 --wait 30 --health-threshold 5
```

**Changing health endpoint(s) of service(s)**

Update the dictionary located inside the `healer.py` script
```python
# ── Service configuration ─────────────────────────────────────────────────────

# Maps the compose service name → the host URL for its /health endpoint.
# Edit this if you change port mappings in docker-compose.yml.
SERVICE_HEALTH_URLS: dict[str, str] = {
    "service-alpha": "http://localhost:8080/health",
    "service-beta":  "http://localhost:8081/health",
}
```

---

## Reading the Log File

`healer.log` is written in plain text (no colour codes) alongside the script
and persists across healer restarts:

```bash
# Stream it live
tail -f healer.log

# Count total restarts per service
grep "RESTARTING" healer.log | grep -o "\[service-[a-z]*\]" | sort | uniq -c

# Find all OOM events
grep "OOM-KILLED" healer.log

# Find all /health failures
grep "probe FAILED" healer.log
```

---

## Switching to Docker-Native Restarts

If you want Docker Compose to restart containers itself instead of using
`healer.py`, change the `restart` field in `docker-compose.yml`:

```yaml
restart: on-failure      # restart on non-zero exit (covers crash + OOM)
restart: unless-stopped  # always restart unless you explicitly stop it
```

Note that Docker's built-in restart policy has no configurable back-off, retry
cap, or logging — `healer.py` provides all three. The two approaches can also
be combined: set `restart: on-failure` for basic crash recovery and run
`healer.py` on top for application-level health monitoring and alerting.

---

## Stopping Everything

```bash
# Terminal 2 — stop the healer
Ctrl-C

# Any terminal — stop and remove the containers
docker compose down

# Also remove the built images
docker compose down --rmi local
```
