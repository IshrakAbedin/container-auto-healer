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
		port = "8081"
	}
	name := os.Getenv("SERVICE_NAME")
	if name == "" {
		name = "service-beta"
	}

	runtime.GOMAXPROCS(1)

	mux := http.NewServeMux()

	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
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

	mux.HandleFunc("/chaos/cpu-spike", func(w http.ResponseWriter, r *http.Request) {
		duration := 30 * time.Second
		log.Printf("[CHAOS] CPU spike for %s", duration)
		fmt.Fprintf(w, "CPU spike started for %s\n", duration)
		installFreeze()
		go func() {
			runtime.LockOSThread()
			deadline := time.Now().Add(duration)
			for time.Now().Before(deadline) {
			}
			runtime.UnlockOSThread()
			liftFreeze()
			log.Println("[CHAOS] CPU spike ended — service restored")
		}()
	})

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

	mux.HandleFunc("/chaos/hang", func(w http.ResponseWriter, r *http.Request) {
		log.Println("[CHAOS] hang activated")
		fmt.Fprintln(w, "hang activated — /health will block indefinitely")
		installFreeze()
		atomic.StoreInt32(&healthy, 0)
	})

	log.Printf("[%s] listening on :%s (GOMAXPROCS=%d)", name, port, runtime.GOMAXPROCS(0))
	log.Fatal(http.ListenAndServe(":"+port, mux))
}
