package main

import (
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"runtime"
	"sync"
	"sync/atomic"
	"time"
)

var (
	healthy      int32 = 1
	startTime          = time.Now()
	requestCount int64
	oomBomb      [][]byte

	// freezeMu + freezeCh implement a mutex-protected freeze gate.
	//
	// When freezeCh is non-nil, the /health handler blocks on it — simulating
	// a completely unresponsive service. Using a mutex-guarded pointer (rather
	// than a plain global channel) ensures the channel is visible to all
	// goroutines the instant it is set, with zero race window.
	//
	// Previous approaches that didn't work:
	//   • SIGSTOP via syscall.Kill(os.Getpid(), SIGSTOP): Go's runtime
	//     delivers signals to individual OS threads, not the whole process.
	//     In a container the signal may be silently dropped depending on
	//     capabilities and user namespace mapping.
	//   • Plain global channel without mutex: race between the goroutine that
	//     writes the channel and goroutines that read it — a /health request
	//     that entered the handler before the channel was set would proceed
	//     normally and return 200.
	//   • LockOSThread without GOMAXPROCS(1): Go freely creates extra OS
	//     threads beyond GOMAXPROCS to service blocking syscalls, so the HTTP
	//     listener always had a spare thread available.
	freezeMu sync.RWMutex
	freezeCh chan struct{}
)

func frozen() chan struct{} {
	freezeMu.RLock()
	ch := freezeCh
	freezeMu.RUnlock()
	return ch
}

func installFreeze() {
	freezeMu.Lock()
	if freezeCh == nil {
		freezeCh = make(chan struct{})
	}
	freezeMu.Unlock()
}

func liftFreeze() {
	freezeMu.Lock()
	if freezeCh != nil {
		close(freezeCh)
		freezeCh = nil
	}
	freezeMu.Unlock()
}

func main() {
	port := os.Getenv("PORT")
	if port == "" {
		port = "8080"
	}
	name := os.Getenv("SERVICE_NAME")
	if name == "" {
		name = "service-alpha"
	}

	// GOMAXPROCS(1): restrict Go to a single OS thread for goroutine scheduling.
	//
	// This is what makes the cpu-spike chaos actually work. With only 1 thread:
	//   - the spin-loop goroutine calls LockOSThread(), owning that sole thread
	//   - /health goroutines are created by the HTTP server but have no thread
	//     to run on — they sit in the run queue indefinitely
	//   - the healer's probe times out because the response is never written
	//
	// Without GOMAXPROCS(1), Go would spawn a new OS thread for the TCP accept
	// loop and serve /health on it, making the freeze invisible to the healer.
	//
	// The freeze channel approach (for hang) works regardless of GOMAXPROCS
	// because it blocks at the Go scheduler level — the goroutine is parked
	// waiting on the channel select, consuming no thread.
	runtime.GOMAXPROCS(1)

	mux := http.NewServeMux()

	// ── Health ───────────────────────────────────────────────────────────────
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		// If the freeze gate is installed, block here.
		// This goroutine parks on the channel — it holds no OS thread while
		// waiting, so it does not interfere with other goroutines.
		// The healer's probe times out because we never write the response.
		if ch := frozen(); ch != nil {
			<-ch
		}
		if atomic.LoadInt32(&healthy) == 0 {
			w.WriteHeader(http.StatusServiceUnavailable)
			json.NewEncoder(w).Encode(map[string]string{"status": "unhealthy", "service": name})
			return
		}
		w.WriteHeader(http.StatusOK)
		json.NewEncoder(w).Encode(map[string]string{"status": "ok", "service": name})
	})

	mux.HandleFunc("/status", func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt64(&requestCount, 1)
		var ms runtime.MemStats
		runtime.ReadMemStats(&ms)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"service":       name,
			"uptime":        time.Since(startTime).String(),
			"requests":      atomic.LoadInt64(&requestCount),
			"healthy":       atomic.LoadInt32(&healthy) == 1,
			"goroutines":    runtime.NumGoroutine(),
			"heap_alloc_mb": ms.HeapAlloc / 1024 / 1024,
		})
	})

	// ── Chaos endpoints ──────────────────────────────────────────────────────

	mux.HandleFunc("/chaos/unhealthy", func(w http.ResponseWriter, r *http.Request) {
		atomic.StoreInt32(&healthy, 0)
		log.Println("[CHAOS] health set to UNHEALTHY")
		fmt.Fprintln(w, "health set to unhealthy")
	})

	mux.HandleFunc("/chaos/recover", func(w http.ResponseWriter, r *http.Request) {
		atomic.StoreInt32(&healthy, 1)
		liftFreeze()
		log.Println("[CHAOS] recovered")
		fmt.Fprintln(w, "health restored")
	})

	mux.HandleFunc("/chaos/crash", func(w http.ResponseWriter, r *http.Request) {
		log.Println("[CHAOS] crashing")
		fmt.Fprintln(w, "crashing...")
		go func() {
			time.Sleep(50 * time.Millisecond)
			os.Exit(1)
		}()
	})

	// CPU spike: installs the freeze gate AND burns the sole OS thread.
	// GOMAXPROCS=1 means only one OS thread services Go goroutines.
	// LockOSThread pins this goroutine to that thread for 30 s.
	// Result: /health goroutines are queued but never scheduled → probe times out.
	// The freeze gate is belt-and-suspenders — it ensures /health blocks even
	// if the scheduler somehow finds a spare thread.
	mux.HandleFunc("/chaos/cpu-spike", func(w http.ResponseWriter, r *http.Request) {
		duration := 30 * time.Second
		log.Printf("[CHAOS] CPU spike for %s", duration)
		fmt.Fprintf(w, "CPU spike started for %s\n", duration)
		installFreeze()
		go func() {
			runtime.LockOSThread()
			deadline := time.Now().Add(duration)
			for time.Now().Before(deadline) {
				// tight spin — sole OS thread is consumed for 30 s
			}
			runtime.UnlockOSThread()
			liftFreeze()
			log.Println("[CHAOS] CPU spike ended — service restored")
		}()
	})

	// OOM bomb: allocates 10 MB every 200 ms until OOM-killed.
	mux.HandleFunc("/chaos/oom", func(w http.ResponseWriter, r *http.Request) {
		log.Println("[CHAOS] OOM bomb started")
		fmt.Fprintln(w, "OOM bomb started — container will be killed by kernel")
		go func() {
			for {
				chunk := make([]byte, 10*1024*1024)
				for i := range chunk {
					chunk[i] = 0xFF
				}
				oomBomb = append(oomBomb, chunk)
				log.Printf("[CHAOS] allocated %d MB total", len(oomBomb)*10)
				time.Sleep(200 * time.Millisecond)
			}
		}()
	})

	// Hang: installs the freeze gate with no auto-lift.
	// Every /health call blocks until the container is restarted.
	mux.HandleFunc("/chaos/hang", func(w http.ResponseWriter, r *http.Request) {
		log.Println("[CHAOS] hang activated")
		fmt.Fprintln(w, "hang activated — /health will block indefinitely")
		installFreeze()
		atomic.StoreInt32(&healthy, 0)
	})

	log.Printf("[%s] listening on :%s (GOMAXPROCS=%d)", name, port, runtime.GOMAXPROCS(0))
	log.Fatal(http.ListenAndServe(":"+port, mux))
}
