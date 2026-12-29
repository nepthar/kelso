package relay

import (
	"context"
	"maps"
	"net"
	"testing"
	"testing/synctest"
	"time"

	"github.com/nepthar/kelso/bouncer/internal/visit"
	"github.com/nepthar/kelso/bouncer/tunnel"
)

func TestOnlyFirstCloseCounts(t *testing.T) {
	for _, why := range []visit.Reason{
		visit.AddressLimit, visit.Busy, visit.NoHostname, visit.Closed, visit.Unknown, visit.Full, visit.Stalled, {Filter: "block"}, {},
	} {
		a, b := net.Pipe()
		v := &visitor{Conn: a}
		r := Relay{visitors: map[*visitor]bool{v: true}, pending: emptyReport()}
		r.finish(v, why)
		r.finish(v, visit.Closed)
		b.Close()
		want := emptyReport()
		if why.Closed != "" {
			want.Closed[why.Closed] = 1
		}
		if why.Filter != "" {
			want.Dropped[why.Filter] = 1
		}
		if len(r.visitors) != 0 || !maps.Equal(r.pending.Closed, want.Closed) || !maps.Equal(r.pending.Dropped, want.Dropped) {
			t.Errorf("close %+v: %+v", why, r.pending)
		}
	}
}

func TestRefusalLimit(t *testing.T) {
	for _, limit := range []int{0, 1, 2} {
		r := Relay{cfg: Config{Refusals: limit}, pending: emptyReport()}
		v := &visitor{}
		r.countLocked(v, visit.NoHostname)
		v.Name = "app.example.com"
		r.countLocked(v, visit.Reason{Filter: "block"})
		r.countLocked(v, visit.Full)
		got := r.pending.Refusals
		if len(got) != limit || r.pending.Closed["no-hostname"] != 1 || r.pending.Dropped["block"] != 1 || r.pending.Closed["full"] != 1 {
			t.Fatalf("limit %d: %+v", limit, r.pending)
		}
		if limit > 0 && (got[0].Name != "" || got[0].Reason != "no-hostname" || got[0].Time.IsZero()) {
			t.Fatal(got)
		}
		if limit == 2 && (got[1].Name != v.Name || got[1].Reason != "blocked" || got[1].Rule != "block") {
			t.Fatal(got)
		}
	}
}

func TestSweep(t *testing.T) {
	now := time.Unix(300, 0)
	r := Relay{cfg: Config{Refusals: 64}, state: &tunnel.State{Limit: tunnel.MaxSlots, Names: []string{"active", "idle"}}, visitors: map[*visitor]bool{}, pending: emptyReport()}
	for _, name := range []string{"active", "idle", "gone"} {
		a, b := net.Pipe()
		defer b.Close()
		v := &visitor{Conn: a, Visitor: visit.Visitor{Name: name}, started: now}
		v.ctx, v.stop = context.WithCancel(t.Context())
		if name == "idle" {
			v.started = now.Add(-2 * time.Minute)
		}
		r.visitors[v] = true
		r.active++
	}
	r.sweep(now)
	if r.active != 1 || r.pending.Closed["stalled"] != 1 || r.pending.Closed["unknown-name"] != 1 {
		t.Fatal(r.pending)
	}
	r.replace(nil, nil)
	if len(r.pending.Refusals) != 0 || r.active != 0 || r.pending.Closed["closed"] != 1 {
		t.Fatal(r.pending)
	}
}

func TestVisitorActivity(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		a, b := net.Pipe()
		defer b.Close()
		v := &visitor{Conn: a, Visitor: visit.Visitor{Name: "x"}, started: time.Now()}
		v.ctx, v.stop = context.WithCancel(t.Context())
		r := Relay{state: &tunnel.State{Limit: tunnel.MaxSlots, Names: []string{"x"}}, visitors: map[*visitor]bool{v: true}, active: 1, pending: emptyReport()}
		time.Sleep(time.Minute)
		go v.progress()
		go v.progress()
		synctest.Wait()
		time.Sleep(time.Minute)
		r.sweep(time.Now())
		if r.active != 1 {
			t.Fatal("visitor expired despite progress")
		}
		time.Sleep(time.Minute)
		r.sweep(time.Now())
		if r.pending.Closed["stalled"] != 1 {
			t.Fatal("visitor did not expire after two idle minutes")
		}
	})
}
