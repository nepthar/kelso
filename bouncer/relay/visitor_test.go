package relay

import (
	"crypto/tls"
	"net"
	"net/netip"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

func TestToClose(t *testing.T) {
	now := time.Unix(500, 0)
	old := now.Add(-time.Minute)
	v := &visitor{addr: netip.MustParseAddrPort("192.0.2.1:1234"), host: "app.example.test"}
	block := &filter{names: []string{v.host}, deadline: now.Add(time.Second)}
	expired := &filter{deadline: now}
	for _, tc := range []struct {
		name     string
		activity activity
		rule     *filter
		want     string
	}{
		{"idle", activity{last: old}, expired, "idle"},
		{"expired", activity{last: now}, expired, ""},
		{"wrong host", activity{last: now}, &filter{names: []string{"other.example.test"}}, ""},
		{"blocked while idle", activity{last: old}, block, "filtered"},
		{"stuck download", activity{last: now, writingVisitor: old}, expired, "stuck"},
		{"stuck upload", activity{last: now, writingHome: old}, expired, "stuck"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			all := []snapshot{{v, tc.activity}}
			rules := ruleset{v.reg: {filters: []*filter{tc.rule}}}
			got := toClose(all, rules, now, time.Minute)
			if tc.want == "" && len(got) == 0 {
				return
			}
			if len(got) != 1 || got[0].reason != tc.want || got[0].v != v || (tc.want == "filtered" && got[0].filter != block) {
				t.Fatalf("got %+v, want %q", got, tc.want)
			}
		})
	}
}

func TestPressureClosesLongestStallsPerTunnel(t *testing.T) {
	now := time.Unix(500, 0)
	a, b := new(registration), new(registration)
	var all []snapshot
	add := func(reg *registration, activity activity) *visitor {
		v := &visitor{reg: reg}
		all = append(all, snapshot{v, activity})
		return v
	}
	oldest := add(a, activity{writingVisitor: now.Add(-time.Hour)})
	add(b, activity{writingVisitor: now.Add(-time.Hour)})
	add(a, activity{writingHome: now.Add(-time.Hour)})
	add(a, activity{writingVisitor: now.Add(-time.Millisecond)})
	for range 56 {
		add(a, activity{writingVisitor: now.Add(-time.Second)})
	}
	second := add(a, activity{pacing: true, pacingVisitor: now.Add(-time.Minute)})
	got := toClose(all, ruleset{a: {}, b: {}}, now, 0)
	if len(got) != 2 || got[0].v != oldest || got[1].v != second {
		t.Fatalf("want only the two longest stalls on a, got %+v", got)
	}
}

func TestSweepUsesRulesAtStart(t *testing.T) {
	reg := new(registration)
	reg.applied.Store(&applied{})
	v := &visitor{reg: reg}
	r := &Relay{visitors: map[*visitor]bool{v: true}}
	all, rules, now := r.snapshot()
	reg.applied.Store(&applied{filters: []*filter{{id: "new"}}})
	if got := toClose(all, rules, now, 0); len(got) != 0 {
		t.Fatal("a later rule changed this pass")
	}
	all, rules, now = r.snapshot()
	if got := toClose(all, rules, now, 0); len(got) != 1 || got[0].reason != "filtered" {
		t.Fatal("the next pass missed the new rule")
	}
}

func TestVisitorPacing(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		reg := new(registration)
		reg.applied.Store(&applied{})
		r := &Relay{cfg: Config{MbpsPerAddr: 1, MaxConnsPerAddr: 100}, byAddress: map[netip.Prefix]*addressUsage{}, visitors: map[*visitor]bool{}}
		key := visitorKey(netip.MustParseAddr("2001:db8::1"))
		u := r.admit(key)
		start := time.Now()
		for _, upload := range []bool{true, false} {
			if got := u.reserve(start, upload, 32768); !got.Equal(start) {
				t.Fatalf("first burst delayed until %v", got)
			}
		}
		r.leave(key)
		for range 60 {
			v := &visitor{usage: r.admit(key), start: start, reg: reg, stats: &r.stats}
			r.visitors[v] = true
			go func() {
				v.Writing(t.Context(), false, 32768)
				v.Written(false, 32768)
			}()
		}
		synctest.Wait()
		all, rules, now := r.snapshot()
		if got := toClose(all, rules, now, time.Minute); len(got) > 0 {
			t.Fatalf("paced downloads closed as stalled: %v", got)
		}
		time.Sleep(262144 * time.Microsecond)
		synctest.Wait()
		var sent int64
		for v := range r.visitors {
			sent += v.toVisitor.bytes.Load()
		}
		if sent != 32768 {
			t.Fatalf("sent %d bytes after one chunk interval", sent)
		}
		time.Sleep(time.Second - 262144*time.Microsecond)
		synctest.Wait()
		all, rules, now = r.snapshot()
		// Three of the 60 downloads have drained their first chunk.
		got := toClose(all, rules, now, time.Second)
		if len(got) != 1 || got[0].reason != "tunnel pressure" {
			t.Fatalf("want one pressure close, got %+v", got)
		}
		time.Sleep(time.Minute)
		synctest.Wait()
		for range 60 {
			r.leave(key)
		}
		if len(r.byAddress) != 0 {
			t.Fatal("kept replenished visitor")
		}
	})
}

type visitorPipe struct{ net.Conn }

func (visitorPipe) RemoteAddr() net.Addr {
	return &net.TCPAddr{IP: net.IPv4(192, 0, 2, 1), Port: 10000}
}
func (visitorPipe) LocalAddr() net.Addr { return &net.TCPAddr{IP: net.IPv4(192, 0, 2, 2), Port: 443} }

func TestFilterDuringPacedHello(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const host = "app.example.test"
		reg := new(registration)
		reg.applied.Store(&applied{})
		r := &Relay{cfg: Config{SNITimeout: time.Second}, claims: map[string][]*registration{host: {reg}}, slots: make(chan struct{}, 1)}
		client, server := net.Pipe()
		defer client.Close()
		usage := &addressUsage{mbps: 1, upload: time.Now().Add(time.Second)}
		go tls.Client(client, &tls.Config{ServerName: host}).Handshake()
		r.startPeek(usage)
		go r.handleVisitor(t.Context(), visitorPipe{server}, usage)
		synctest.Wait()
		if !usage.upload.After(time.Now().Add(time.Second)) {
			t.Fatal("hello was not queued")
		}
		f := &filter{dropped: new(atomic.Uint64)}
		reg.applied.Store(&applied{filters: []*filter{f}})
		time.Sleep(2 * time.Second)
		synctest.Wait()
		if f.dropped.Load() != 1 || r.stats.filtered.Load() != 1 {
			t.Fatal("new filter missed the queued hello")
		}
	})
}
