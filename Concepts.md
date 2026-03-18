# Container Auto-Healing: Concepts, Failure Modes, and Implementation Guide

This document explains what container auto-healing is, why it matters, what
can go wrong with a running container in production, and how an auto-healer
detects and responds to each failure class. It is written so that anyone can
read it and build their own healer from scratch, independent of the specific
implementation in this project.

---

## Table of Contents

1. [What Is Auto-Healing?](#1-what-is-auto-healing)
2. [The Detection Problem](#2-the-detection-problem)
3. [Failure Mode 1 — Application-Level Unhealthy](#3-failure-mode-1--application-level-unhealthy)
4. [Failure Mode 2 — Process Crash](#4-failure-mode-2--process-crash)
5. [Failure Mode 3 — Out-of-Memory Kill](#5-failure-mode-3--out-of-memory-kill)
6. [Failure Mode 4 — Unresponsive / Frozen Service](#6-failure-mode-4--unresponsive--frozen-service)
7. [Failure Mode 5 — Missing Container](#7-failure-mode-5--missing-container)
8. [Failure Mode 6 — Paused Container](#8-failure-mode-6--paused-container)
9. [The Restart Decision](#9-the-restart-decision)
10. [Back-off and Retry Limits](#10-back-off-and-retry-limits)
11. [Health Probing Strategy](#11-health-probing-strategy)
12. [Building Your Own Healer — Checklist](#12-building-your-own-healer--checklist)
13. [What Auto-Healing Cannot Fix](#13-what-auto-healing-cannot-fix)
14. [Production Considerations](#14-production-considerations)

---

## 1. What Is Auto-Healing?

A containerised service can fail in many ways that have nothing to do with bad
code: a transient memory spike, a dependency that temporarily disappears, a
kernel that kills the process to protect the host, or a deadlock that freezes
the application without terminating it. Left alone, a failed container simply
stays failed. Users see errors, downstream services time out, and an on-call
engineer gets paged at 3 AM.

Auto-healing is the practice of having a dedicated watchdog process observe
each container continuously and take corrective action — typically a restart —
the moment it detects a problem. The goal is to reduce mean time to recovery
(MTTR) from "however long it takes someone to notice and respond" to "the
number of seconds it takes the watchdog to detect and restart."

A well-designed auto-healer does three things:

1. **Detects** failures quickly and precisely — distinguishing a crashed process
   from a slow one, and an OOM kill from a deliberate shutdown.
2. **Recovers** automatically — restarting the container without human
   intervention in the common case.
3. **Escalates** when recovery isn't working — stopping after a configurable
   number of attempts and alerting a human rather than creating an endless
   restart loop that masks a deeper problem.

---

## 2. The Detection Problem

There are two fundamentally different sources of information about a container's
health:

### 2a. Container State (via `docker inspect`)

The Docker daemon tracks the low-level state of every container. You can read
this with:

```bash
docker inspect <container_name>
```

The fields that matter for auto-healing are all inside the `State` object:

| Field        | Type    | What it tells you                                         |
|--------------|---------|-----------------------------------------------------------|
| `Status`     | string  | `"running"`, `"exited"`, `"dead"`, `"paused"`, etc.      |
| `ExitCode`   | integer | The process exit code (0 = clean, non-zero = problem)     |
| `OOMKilled`  | boolean | `true` if the kernel OOM-killer terminated the process    |
| `Paused`     | boolean | `true` if the container was suspended via `docker pause`  |
| `Health`     | object  | Result of the built-in HEALTHCHECK, if one is configured  |

These fields tell you about the container's *process state* — whether the
process is running, how it exited, and what killed it. They do not tell you
whether the application inside is actually doing useful work.

### 2b. Application Health (via HTTP probe)

A running process is not necessarily a healthy service. The application could
be running fine from the OS's perspective while being completely unable to serve
requests — a deadlock, an exhausted connection pool, a corrupted internal
state, a dependency it can no longer reach.

The standard solution is a dedicated `/health` endpoint in the application that
returns `200 OK` when the service is ready to serve traffic and a non-200 status
(typically `503 Service Unavailable`) when it is not. The healer polls this
endpoint from outside the container and treats repeated failures as a signal
to restart.

### Why You Need Both

Using only container state misses application-level failures (the process is
running but the app is broken). Using only HTTP probes misses low-level
failures that prevent the container from accepting connections at all (OOM kill,
crash). A robust healer uses both sources and checks them in the right order.

---

## 3. Failure Mode 1 — Application-Level Unhealthy

### What it is in the real world

The container is running. The process is alive. The OS is perfectly happy. But
the application has entered a degraded state and cannot serve requests correctly.

Common real-world causes:
- **Lost database connection.** The app's connection pool is exhausted or the
  database restarted and the app hasn't reconnected. Queries fail but the
  process keeps running.
- **Dependency unavailable.** A downstream microservice, message broker, or
  cache is unreachable. The app can't complete requests but doesn't crash.
- **Corrupted internal state.** A bug caused an internal data structure to
  become inconsistent. The app is stuck in an error state it can't recover
  from on its own.
- **Certificate or credential expiry.** An API key or TLS certificate expired
  mid-run. The app still starts and runs but every outbound call fails.
- **Partial startup failure.** The app started but a background initialisation
  task (loading a model, warming a cache) failed silently. The process is alive
  but not ready.

### How to detect it

The application must expose a `/health` endpoint that actively checks its own
readiness — not just "am I running?" but "can I actually serve a request right
now?" A well-designed health endpoint will:

- Ping the database and return `503` if it can't connect.
- Check that required background jobs are running.
- Verify that critical dependencies are reachable.
- Return `200` only when all of the above pass.

The healer polls this endpoint on a regular interval. A single failure is not
enough — network blips, slow GC pauses, and brief scheduler delays can all
cause one probe to fail innocuously. The healer counts *consecutive* failures
and only triggers a restart after reaching a configurable threshold (typically
3). This mirrors what Docker's own `HEALTHCHECK retries` field does.

```
poll /health every 5 seconds
  failure #1 → log WARNING, continue
  failure #2 → log WARNING, continue
  failure #3 → threshold reached → restart
```

### How the healer responds

```python
# From healer.py: check_http_health()
healthy, reason = probe_health(url, self.health_timeout)

if not healthy:
    state.consecutive_failures += 1
    if state.consecutive_failures >= self.health_threshold:
        self.restart_container(name, f"unhealthy (/health: {reason})")
```

The healer calls `docker compose restart <service>`, which stops and restarts
the container while preserving all its configuration (environment variables,
volume mounts, memory limits, port bindings). On restart, the application
re-initialises from scratch — reconnecting to the database, reloading
credentials, re-warming caches — which resolves the majority of transient
degraded states.

### Key design decision: threshold vs. immediate

Setting the threshold to 1 (restart on any single failure) makes recovery
faster but causes unnecessary restarts during transient blips. Setting it too
high delays recovery. A threshold of 3 with a 5-second interval means you
detect a genuine failure in 15 seconds while tolerating brief hiccups — a
reasonable production default.

---

## 4. Failure Mode 2 — Process Crash

### What it is in the real world

The process terminates unexpectedly with a non-zero exit code. The container
transitions to `exited` status.

Common real-world causes:
- **Unhandled exception / panic.** A code path hits a nil pointer, array out
  of bounds, or uncaught exception that terminates the process.
- **Fatal signal.** Something sends `SIGTERM`, `SIGKILL`, or `SIGABRT` to the
  process — another process, a script, or the OS itself.
- **Segmentation fault.** A C extension, CGO call, or native library writes to
  invalid memory and the OS sends `SIGSEGV`.
- **Stack overflow.** Infinite recursion exhausts the stack and the runtime
  terminates the process.
- **Explicit exit on unrecoverable error.** Well-written services sometimes
  deliberately call `os.Exit(1)` when they encounter a state they cannot
  recover from, preferring a clean restart over running in a broken state.

### How to detect it

This is the simplest failure to detect. `docker inspect` returns
`State.Status = "exited"` and `State.ExitCode != 0`. The healer doesn't need
to wait for HTTP probe failures — the container is already dead, so there's no
point probing it. Detection happens on the very next poll cycle after the crash,
which at a 5-second interval means recovery begins within 5 seconds.

```python
# From healer.py: check_container()
if status in ("exited", "dead"):
    self.log.error(f"[{name}] EXITED (code={exit_code}) — restarting")
    self.restart_container(name, f"exited (code={exit_code})")
    return
```

The `return` after detecting a crash is important: there is no point running
the HTTP health probe on a container that isn't running.

### Exit code 0 vs. non-zero

An exit code of 0 means the process shut down cleanly and intentionally — for
example, you ran `docker compose stop`. A healer should generally not restart
on exit code 0, as it indicates a deliberate shutdown. The `restart: "no"`
policy in `docker-compose.yml` combined with the healer's own logic handles
this: the healer detects `exited` and restarts, but if you explicitly stop the
stack with `docker compose down`, the healer itself is stopped first.

### Exit code 137

Exit code 137 means the process was killed by `SIGKILL` (signal 9). This is
often caused by the OOM killer (see next section) or by Docker itself during
a forced stop. The healer checks `OOMKilled` before checking the exit code so
the restart reason is always precise.

---

## 5. Failure Mode 3 — Out-of-Memory Kill

### What it is in the real world

The Linux kernel's OOM (Out-of-Memory) killer forcibly terminates the process
when it exceeds its memory limit. Docker enforces per-container memory limits
using Linux cgroups, and when a container's RSS (Resident Set Size) exceeds
that limit, the kernel sends `SIGKILL` to the process.

Common real-world causes:
- **Memory leak.** The application allocates memory and never releases it.
  Over hours or days the RSS grows until it hits the limit.
- **Traffic spike.** Sudden high request volume causes more in-memory data than
  the container was sized for.
- **Large payload processing.** Processing an unexpectedly large file, message,
  or batch loads far more data into memory than normal requests do.
- **Misconfigured memory limit.** The container was given a limit that is too
  small for the workload it is running.
- **Runaway goroutine / thread leak.** Each goroutine or thread allocates a
  stack. A leak causes the aggregate stack memory to grow unboundedly.

### How to detect it

Docker sets `State.OOMKilled = true` in the container's inspect data when the
kernel OOM-killer was responsible for the termination. This flag provides a
definitive, unambiguous signal distinct from a normal crash — even though both
result in `Status = "exited"` and `ExitCode = 137`.

The healer checks `OOMKilled` **before** checking the exit status, so the
restart reason logged is always "OOM-killed" rather than the less informative
"exited (code=137)":

```python
# From healer.py: check_container()
# OOMKilled is checked before status == "exited"
if oom_killed:
    self.log.error(f"[{name}] OOM-KILLED (out of memory) — restarting")
    self.restart_container(name, "OOM-killed")
    return
```

### Important timing note

`OOMKilled` is set to `true` when the container is killed and **cleared back
to `false` once the container is restarted**. If the healer's poll happens
after the restart has already been initiated (by another mechanism) or if the
restart is very fast, the flag may already be cleared by the time the healer
looks. The `exited` check serves as an unconditional fallback: a dead container
is always restarted regardless of what killed it.

### Responding to OOM correctly

Restarting after an OOM kill gives the service a fresh empty heap, but if the
root cause is a genuine memory leak, the container will simply grow and be
killed again. A good healer logs OOM events distinctly so they can be
aggregated and alerted on. Seeing the same container OOM-killed repeatedly is
a signal to investigate the application — not just keep restarting it.

---

## 6. Failure Mode 4 — Unresponsive / Frozen Service

### What it is in the real world

The process is running. From the OS's perspective everything is fine. But the
service has stopped responding to requests — it is completely unreachable.

Common real-world causes:
- **Deadlock.** Two goroutines (or threads) are each waiting for a lock held by
  the other. Both are blocked forever. The HTTP server can't accept new
  connections because no goroutine is available to handle them.
- **Infinite loop in a critical path.** A request hits a code path with a
  missing or incorrect loop termination condition. That goroutine spins forever,
  and if it holds a critical lock, it blocks all other goroutines that need that
  lock.
- **Exhausted thread pool.** All worker threads are blocked waiting for a
  resource (a slow database query, a network call that never returns, a full
  queue). New requests queue up but never get processed.
- **Blocking system call.** A call to a slow filesystem, a blocking network
  read with no timeout, or a waiting `accept()` that never returns can freeze
  the goroutine responsible for serving requests.
- **Resource starvation.** Another process on the host is consuming so much CPU
  that this container's threads never get scheduled. The process appears "alive"
  but makes no progress.

### Why this is harder to detect than a crash

A crashed process changes state (`exited`). A frozen process does not — it
stays `running` indefinitely. The only way to detect it is to actively attempt
communication with it and observe the failure. This is exactly what the HTTP
health probe provides.

When a service is frozen, one of two things happens to the probe:

- **Connection refused.** The TCP stack isn't accepting new connections. The
  healer's socket connect attempt fails immediately with `ECONNREFUSED`.
- **Timeout.** The connection is accepted but the response never arrives within
  the probe timeout. The healer's `urllib.request.urlopen` call raises a
  `socket.timeout` exception.

Both are treated identically by the healer: a failed probe that increments the
consecutive-failure counter.

### The consecutive-failure threshold is critical here

A single timeout does not mean the service is truly frozen. It could be a
momentary GC pause, a slow response on a loaded system, or a network hiccup.
Only after N consecutive failures (default: 3) does the healer conclude the
service is genuinely unresponsive and trigger a restart. This eliminates false
positives from transient slowness.

---

## 7. Failure Mode 5 — Missing Container

### What it is in the real world

The container no longer exists at all — not paused, not stopped, simply gone.
`docker inspect <name>` returns an empty result.

Common real-world causes:
- **Manual removal.** Someone ran `docker rm <container>` or
  `docker compose down` without stopping the healer first.
- **Docker daemon restart.** In some configurations, a Docker daemon restart
  can remove containers that were not configured to restart automatically.
- **Automation conflict.** Another CI/CD pipeline, deployment script, or
  infrastructure-as-code tool tore down and recreated the stack while the
  healer was running.
- **Disk full.** In rare cases, an extremely full disk can cause Docker to fail
  to write container state and orphan containers.

### How to detect it

```python
info = docker_inspect(name)
if info is None:
    # Container does not exist — must recreate it
```

`docker inspect` returns an empty JSON array `[]` (parsed to `None` here) when
the container doesn't exist, as opposed to returning state data for a stopped
or exited container.

### How the healer responds

A simple `docker compose restart` won't work here — you can't restart a
container that doesn't exist. The healer must use `docker compose up -d`, which
reads the `docker-compose.yml` definition and creates the container from scratch:

```python
run_streaming(
    self.compose_cmd + ["up", "-d", name],
    cwd=self.project_dir,
    log_file=self.log_file,
)
```

This is the heaviest recovery action — it pulls images if needed, creates
volumes, attaches networks, and starts the container — but it correctly handles
the case where the container needs to be created, not just restarted.

---

## 8. Failure Mode 6 — Paused Container

### What it is in the real world

A container can be suspended via `docker pause`, which uses Linux cgroups
freezer to stop all processes in the container from being scheduled. The
container is not stopped or removed — it is simply frozen in place, consuming
memory but not CPU.

Common real-world causes:
- **Manual intervention gone wrong.** An operator paused a container to
  inspect its state and forgot to unpause it.
- **Automation tool.** A deployment tool, resource manager, or maintenance
  script paused the container for an operation and failed before unpausing.
- **Testing.** A developer paused a container as part of a debugging session
  and disconnected.

### How to detect it

`docker inspect` returns `State.Paused = true`. Unlike a frozen application
(which stays `Status = "running"`), a paused container is explicitly marked
with this flag.

### How the healer responds

A paused container doesn't need to be restarted — it just needs to be
unpaused. The healer calls `docker unpause` rather than `docker compose restart`,
which is faster (no process termination or startup) and preserves the exact
state the container was in:

```python
if paused:
    run(["docker", "unpause", name])
    return
```

Critically, the healer returns immediately after unpausing and does not trigger
the HTTP health probe or the restart logic for this poll cycle.

---

## 9. The Restart Decision

All failure modes except "paused" ultimately lead to the same action:
`docker compose restart <service>`. But the healer doesn't just fire this
blindly — it applies several layers of logic to make the restart safe.

### Priority ordering

The healer checks conditions in a specific order, and returns as soon as one
matches. The order matters:

```
1. Container missing?    → compose up -d   (can't restart what doesn't exist)
2. OOMKilled == true?    → compose restart  (check before exited for precise logging)
3. Paused == true?       → docker unpause   (unpause, not restart)
4. Status == exited?     → compose restart  (process is dead)
5. /health probe failed? → compose restart  (process is alive but sick)
6. Everything OK         → log and continue
```

If OOMKilled were checked after the exited status, both conditions would match
for an OOM kill, but the logged reason would be the less informative
"exited (code=137)" rather than "OOM-killed". The ordering gives you better
observability.

### `compose restart` vs. `compose up -d`

`docker compose restart` is preferred because:
- It is fast — no image pulling, no network/volume setup.
- It preserves the container's configuration exactly as defined in
  `docker-compose.yml`.
- It is idempotent on a running container.

`docker compose up -d` is the fallback when `restart` fails, and the primary
action when the container is missing. It is slower but more robust — it will
create the container if it doesn't exist, pull missing images, and reattach
all configured resources.

---

## 10. Back-off and Retry Limits

### The restart storm problem

If a service has a bug that causes it to crash immediately on startup, a naive
healer that restarts it instantly and unconditionally will create a tight loop:
crash → restart → crash → restart → ... This consumes CPU, floods logs, and
can cause cascading failures if the service's repeated startup attempts stress
shared resources (database connections, network ports, etc.).

### Exponential back-off

After each restart attempt, the healer waits longer before the next one:

```
attempt 1 → wait 1 × base_wait  (e.g. 8 s)
attempt 2 → wait 2 × base_wait  (e.g. 16 s)
attempt 3 → wait 3 × base_wait  (e.g. 24 s)
...
```

The back-off is measured from the time of the last restart attempt. If the
container has been running for longer than the back-off window when the next
failure occurs, the restart proceeds immediately — the back-off only applies
to rapid successive failures.

```python
# From healer.py: restart_container()
backoff = self.wait_after_restart * (state.restart_count + 1)
elapsed = time.time() - state.last_restart_ts
if elapsed < backoff:
    # Too soon — skip this cycle
    return
```

### Max-retry cap

After a configurable maximum number of restart attempts (default: 5), the
healer logs an error and stops trying. This is intentional: if a service has
crashed 5 times in a row, restarting it a 6th time is unlikely to help. The
right response is human investigation. The healer escalates by logging a
prominent `GAVE UP` error and leaving the container in its failed state so
that monitoring systems can alert on it.

```python
if state.restart_count >= self.max_retries:
    self.log.error(
        f"[{name}] GAVE UP after {self.max_retries} restarts — "
        "manual intervention required"
    )
    return
```

### Auto-recovery counter reset

If a service successfully runs through a complete poll cycle in a healthy state
after having been restarted, the restart counter resets to zero. This means a
service that occasionally crashes but recovers successfully (e.g. once a week
due to a memory leak) won't accumulate towards the max-retry cap over time.
Only *consecutive rapid* failures are counted against the cap.

---

## 11. Health Probing Strategy

### The probe itself

The simplest and most universal health probe is an HTTP GET to a dedicated
endpoint. The healer uses Python's `urllib.request.urlopen` with a configurable
timeout:

```python
def probe_health(url: str, timeout: float) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except OSError as exc:
        return False, str(exc)
```

The `OSError` catch covers `ConnectionRefusedError` (service not listening),
`socket.timeout` (service not responding), and other network-level failures.
All of these are treated as health failures regardless of cause.

### What the /health endpoint should check

A `/health` endpoint that simply returns `200 OK` always is useless — it only
tells you that the HTTP framework is alive, not that the service is functional.
For real-world services, `/health` should:

- **Verify database connectivity.** Run a lightweight query (`SELECT 1`) and
  return `503` if it fails or times out.
- **Check message queue reachability.** Ping the broker or check queue depth.
- **Validate critical configuration.** Confirm required environment variables
  are set and credentials haven't expired.
- **Check background job health.** Verify that any critical worker goroutines
  or threads are still running.
- **Return quickly.** The health endpoint is called every few seconds. If it
  takes 3+ seconds to respond, it will look like a failure. Keep probes fast
  and avoid heavy computation.

A common pattern is a two-tier health endpoint:
- `/health/live` — "is the process running?" (always fast, minimal checks)
- `/health/ready` — "is the service ready to serve traffic?" (full dependency
  checks)

The healer should probe `/health/ready` (or equivalent). The liveness endpoint
is more useful for Kubernetes-style liveness probes that trigger container
restarts, while the readiness endpoint is what load balancers and healers
should use.

### Probe interval and timeout tuning

| Parameter          | Too low                              | Too high                          | Good default |
|--------------------|--------------------------------------|-----------------------------------|--------------|
| `interval`         | CPU waste, log noise                 | Slow failure detection            | 5–10 s       |
| `timeout`          | False positives on slow responses    | Slow detection of hangs           | 2–5 s        |
| `health_threshold` | Restarts on transient blips          | Slow reaction to real failures    | 2–5           |

The worst-case detection time is `interval × health_threshold`. With defaults
of 5 s and 3, the worst case is 15 s. For latency-sensitive services, reduce
the interval. For stable services with occasional slow GC pauses, increase the
threshold.

### Single-threaded healer: effective cycle time

A healer that probes services sequentially in a single thread has an effective
poll cycle longer than the configured `interval`. Each probe can block for up
to `health_timeout` seconds before returning (a connection that is accepted but
never responds sits open for the full timeout duration). With N services each
timing out, one full cycle takes at least `N × health_timeout` seconds, plus
the `interval` sleep appended afterwards.

With the defaults of `interval=5`, `health_timeout=3`, and 2 services:

```
worst-case cycle = 3s (alpha probe) + 3s (beta probe) + 5s (sleep) = 11s
worst-case detection = 11s × 3 threshold = 33s
```

This is why the hang scenario can appear slow to trigger — the healer is not
broken, it is simply waiting out each probe timeout in sequence.

Mitigations in order of simplicity:

- **Reduce `health_timeout`** — e.g. `--health-timeout 1` halves cycle time
  for two timed-out services. Only viable if your services are always fast to
  respond when healthy.
- **Reduce `interval`** — set it to 0 or 1 for maximum aggression during
  demos (`--interval 1 --health-timeout 2`).
- **Probe concurrently** — in a production healer with many services, run each
  probe in a `threading.Thread` or use `asyncio` so all probes fire in parallel
  and the cycle time is `max(probe_times) + overhead`, not `sum(probe_times)`.
  The implementation here is intentionally simple and sequential.

---

## 12. Building Your Own Healer — Checklist

If you want to build an auto-healer from scratch, here is everything you need
to implement, in order of importance:

### Step 1: Read container state

Use `docker inspect <name>` and parse the JSON output. You need:
- `State.Status` — is the container running, exited, or dead?
- `State.OOMKilled` — was it killed by the OOM killer?
- `State.Paused` — is it suspended?
- `State.ExitCode` — what was the exit code?

Most languages have a way to run a subprocess and capture JSON output. In
Python: `subprocess.run(["docker", "inspect", name], capture_output=True)`.

### Step 2: Probe the HTTP health endpoint

Make an HTTP GET request to `http://localhost:<port>/health` (or whatever
health URL your service exposes) with a short timeout. Treat anything other
than HTTP 200 as a failure. Track consecutive failures per service.

### Step 3: Implement the restart action

Use `docker compose restart <service>` as the primary restart mechanism. Fall
back to `docker compose up -d <service>` if the container is missing. Log
everything — the reason, the attempt number, and the timestamp.

### Step 4: Add back-off and retry limits

Store per-service state: restart count and last restart timestamp. Before
restarting, check whether enough time has elapsed since the last restart
(back-off). After hitting the max retry count, stop restarting and log a
prominent error.

### Step 5: Handle the paused case

Check `State.Paused` separately and call `docker unpause` instead of restart.

### Step 6: Run in a loop

Poll every N seconds. After each poll cycle, sleep. Handle `SIGINT`/`SIGTERM`
gracefully so the healer can be stopped cleanly without leaving orphaned state.

### Step 7: Discover services dynamically

Rather than hardcoding service names, read them from `docker compose config
--services`. This means adding a new service to `docker-compose.yml` is
automatically picked up by the healer on the next poll cycle.

### Minimal viable implementation (pseudocode)

```
service_states = {}   # name → { restart_count, last_restart_ts, fail_streak }

loop forever:
    for each service in compose_services():
        info = docker_inspect(service)

        if info is None:
            compose_up(service)
            continue

        if info.OOMKilled:
            restart(service, "OOM-killed")
            continue

        if info.Paused:
            docker_unpause(service)
            continue

        if info.Status in ("exited", "dead"):
            restart(service, f"exited ({info.ExitCode})")
            continue

        # Process is running — check application health
        ok = http_get(health_url[service], timeout=3s)
        if not ok:
            service_states[service].fail_streak += 1
            if service_states[service].fail_streak >= THRESHOLD:
                restart(service, "unhealthy")
        else:
            service_states[service].fail_streak = 0
            service_states[service].restart_count = 0

    sleep(INTERVAL)


function restart(service, reason):
    state = service_states[service]
    backoff = WAIT * (state.restart_count + 1)
    if now() - state.last_restart_ts < backoff:
        log(f"back-off: {backoff}s not yet elapsed")
        return
    if state.restart_count >= MAX_RETRIES:
        log(f"GAVE UP after {MAX_RETRIES} attempts")
        return
    state.restart_count += 1
    state.last_restart_ts = now()
    state.fail_streak = 0
    compose_restart(service)
    sleep(WAIT)
```

---

## 13. What Auto-Healing Cannot Fix

Auto-healing is a reliability tool, not a correctness tool. Understanding its
limits is as important as understanding its capabilities.

### Persistent crashes

If a bug causes the service to crash every time it starts, restarting it
repeatedly doesn't help. The max-retry cap exists precisely to prevent this.
The healer gives up and signals that human intervention is required.

### Data corruption

If a crash or OOM kill corrupted persistent data (a file, a database record,
a message queue), restarting the service may cause it to load corrupted data
and crash again, or worse, corrupt more data. Auto-healing cannot repair data.

### Cascading failures

If Service A is failing because its database (Service B) is down, restarting
Service A won't help — it will just come back up, fail to connect, and be
restarted again. The healer needs to be combined with dependency-aware logic
or at minimum good logging so the real root cause is visible.

### Configuration errors

A service that fails to start because of a missing environment variable, a
wrong port number, or a bad config file will fail every restart. These require
a human fix.

### Resource exhaustion at the host level

If the host is out of disk, out of memory at the host level (not the container
level), or has an overloaded network, restarting containers won't help and may
make things worse by adding to the resource pressure.

### Security incidents

Auto-healing a compromised container restarts the compromised code. If a
container is failing because it has been exploited, restart-based healing is
the wrong tool. Intrusion detection and incident response are separate concerns.

---

## 14. Production Considerations

### Where to run the healer

The healer must run on the same host as the containers it watches, or at
minimum have access to the Docker socket. Common deployment patterns:

- **As a host service** — run the healer with `systemd` or `supervisor` so it
  starts on boot and is restarted if it crashes.
- **As a privileged container** — run the healer itself in a container with
  the Docker socket mounted (`-v /var/run/docker.sock:/var/run/docker.sock`).
  This is convenient but gives the healer full control over all containers
  on the host.
- **As a sidecar** — in more advanced setups, one healer instance per managed
  service, co-located in the same pod or compose project.

### Alerting, not just restarting

A healer that silently restarts containers indefinitely hides problems. In
production, the healer should emit metrics or send alerts when:
- A container is restarted (any restart is worth knowing about).
- The OOM killer fires (signals the container needs more memory).
- The max-retry cap is hit (requires immediate human investigation).

Integrate with your alerting stack by writing structured logs, emitting
Prometheus metrics, or sending webhook notifications on these events.

### Idempotency and race conditions

If you run multiple healer instances (e.g., for redundancy), they may both
attempt to restart the same container simultaneously. `docker compose restart`
is broadly idempotent, but parallel restarts can cause brief double-restarts
or log confusion. Use a distributed lock (Redis, a database row, a file lock)
or ensure only one healer instance owns each service.

### The healer itself can crash

The healer is a process like any other. It should be run under a process
supervisor (`systemd`, `supervisord`, `s6`) that restarts it automatically
if it exits. The healer's own restart should be fast — it keeps no persistent
state beyond what it reads from Docker and its log file.

### Secrets and the health endpoint

The `/health` endpoint should be lightweight and free of authentication — it
needs to be callable by the healer without credentials. It should also not leak
sensitive information (connection strings, internal IPs, stack traces) in its
response body. Return just `{"status": "ok"}` or `{"status": "unhealthy"}`.

### Gradual rollout and canary deploys

An auto-healer that restarts containers on health failure can interfere with
canary deployments or blue-green rollouts where a service is intentionally in
a transitional state. Consider adding a "maintenance mode" flag that the
deployment pipeline can set to tell the healer to skip restarts for a specific
service during a planned rollout.

---

*This document covers the failure detection and recovery logic implemented in
`healer.py`. For the specific commands and configuration options, see the
`README.md` in this project.*
