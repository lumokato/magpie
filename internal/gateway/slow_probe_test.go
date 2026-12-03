package gateway

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/yetone/magpie/internal/provider"
)

func slowProbeRest(c candidate, until time.Time) {
	restingUntil.Lock()
	restingUntil.m[c.restID()] = until
	restingUntil.note[c.restID()] = Rest{Why: failSlow, Status: 504, Key: c.restID(), Model: c.model, Until: until}
	restingUntil.Unlock()
}

// A model shared by two groups is asked once when its rest ends. Requests
// arriving behind the probe go to the healthy member, not into its queue.
func TestSlowProbeSharedByGroups(t *testing.T) {
	fresh(t)
	var asks atomic.Int32
	entered, finish := make(chan struct{}), make(chan struct{})
	var unblock sync.Once
	defer unblock.Do(func() { close(finish) })
	serveOn(t, "a", "ka", []string{"m"}, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asks.Add(1)
		select {
		case entered <- struct{}{}:
		default:
		}
		<-finish
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, chatStreamOK)
	}))
	serveOn(t, "b", "kb", []string{"m"}, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, chatStreamOK)
	}))
	for _, name := range []string{"G", "H"} {
		if err := provider.SaveGroup(provider.Group{Name: name, Members: []string{"a/m", "b/m"}, Routing: provider.Ordered}); err != nil {
			t.Fatal(err)
		}
	}
	c := candidate{p: provider.Provider{ID: "a"}, rest: "a", model: "m"}
	slowProbeRest(c, time.Now().Add(-time.Second))
	s := New()
	done := make(chan int, 1)
	go func() {
		code, _ := postAs(t, s, "", `{"model":"group/g","stream":true,"messages":[{"role":"user","content":"hi"}]}`)
		done <- code
	}()
	// Synchronize on the upstream request, not on a guessed sleep.
	deadline := time.NewTimer(10 * time.Second)
	defer deadline.Stop()
	select {
	case <-entered:
	case <-deadline.C:
		t.Fatal("probe did not arrive")
	}
	at := time.Now()
	code, body := postAs(t, s, "", `{"model":"group/h","stream":true,"messages":[{"role":"user","content":"hi"}]}`)
	if code != 200 || !strings.Contains(body, "from b") || time.Since(at) > time.Second {
		t.Fatalf("healthy member: %d %s (%s)", code, body, time.Since(at))
	}
	if asks.Load() != 1 {
		t.Fatalf("asked slow member %d times", asks.Load())
	}
	unblock.Do(func() { close(finish) })
	select {
	case code = <-done:
		if code != 200 {
			t.Fatalf("probe: %d", code)
		}
	case <-deadline.C:
		t.Fatal("probe did not finish")
	}
	if _, ok := restOf(c.restID()); ok {
		t.Fatal("successful probe left the rest behind")
	}
	code, _ = postAs(t, s, "", `{"model":"group/g","messages":[{"role":"user","content":"hi"}]}`)
	if code != 200 || asks.Load() != 2 {
		t.Fatalf("did not recover: %d, asks %d", code, asks.Load())
	}
}

func TestSlowRestReturnsRetryWithoutAnAsk(t *testing.T) {
	fresh(t)
	var asks atomic.Int32
	serveOn(t, "a", "ka", []string{"m"}, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { asks.Add(1); io.WriteString(w, chatStreamOK) }))
	c := candidate{p: provider.Provider{ID: "a"}, rest: "a", model: "m"}
	slowProbeRest(c, time.Now().Add(time.Minute))
	s := New()
	rec := httptest.NewRecorder()
	at := time.Now()
	s.Handler().ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"a/m","messages":[{"role":"user","content":"hi"}]}`)))
	if rec.Code != 503 || rec.Header().Get("Retry-After") == "" || asks.Load() != 0 || time.Since(at) > time.Second {
		t.Fatalf("%d, retry %q, asks %d", rec.Code, rec.Header().Get("Retry-After"), asks.Load())
	}
}

func TestSlowProbeLeavesQuotaResetAlone(t *testing.T) {
	fresh(t)
	c := candidate{p: provider.Provider{ID: "a"}, rest: "a#key", model: "m"}
	now := time.Now()
	slowProbeRest(c, now.Add(-time.Second))
	until := now.Add(6 * 24 * time.Hour)
	releaseProbe, _ := takeSlowProbe(c, now)
	if releaseProbe == nil {
		t.Fatal("no recovery probe")
	}
	defer releaseProbe()
	restingUntil.Lock()
	restingUntil.m[c.restKey()] = until
	restingUntil.note[c.restKey()] = Rest{Why: failQuota, Status: 429, Until: until, By: "resets", said: "usage limit"}
	restingUntil.Unlock()
	release, back := takeSlowProbe(c, now)
	if release != nil || !back.IsZero() {
		t.Fatal("slow probe claimed a quota reset")
	}
	r, got, held := timedHeld([]candidate{c})
	if !held || !got.Equal(until) || r.By != "resets" {
		t.Fatalf("quota changed: %+v %s %v", r, got, held)
	}
}
