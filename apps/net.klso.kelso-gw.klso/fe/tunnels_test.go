package main

import (
	"errors"
	"io"
	"net"
	"net/netip"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nepthar/kelso/apps/kelso-gw/fe/testkit"
	"github.com/nepthar/kelso/bouncer/tunnel"
)

func TestPublication(t *testing.T) {
	now := time.Unix(100, 0)
	for _, tc := range []struct {
		problem, caa string
		send, lookup bool
		status       string
	}{
		{"expired", "ok", false, false, "not sent until its certificate is ready"},
		{"expired", "wrong", false, false, "not sent until its certificate is ready"},
		{"", "", false, true, "pending"},
		{"", "wrong", false, true, "not sent until its CAA check passes"},
		{"", "ok", true, true, "pending"},
	} {
		c := check{result: tc.caa, next: now}
		p := publish("example.com", tc.problem, c, now, false)
		if p.send != tc.send || p.lookup != tc.lookup || p.row.Relay != tc.status {
			t.Errorf("%+v gave %+v, send %v, lookup %v", tc, p.row, p.send, p.lookup)
		}
	}
	for _, ok := range []bool{true, false} {
		c := check{}
		result := "failed"
		delay := time.Minute
		if ok {
			result = "ok"
			delay = time.Hour
		}
		c.record(result, now)
		if c.next != now.Add(delay) {
			t.Error("recheck", c)
		}
		due := publish("example.com", "", c, now, false).lookup
		if publish("example.com", "", c, now, true).lookup == ok {
			t.Error("only refusals rechecked on reconnect")
		}
		if due {
			t.Error("rechecked early")
		}
	}
}
func TestExpiryRemovesRelayBlock(t *testing.T) {
	w := newWays(t, map[string][]string{"example.com": {goodCAA}})
	doc := w.doc("open.example.com")
	doc.Rules = []ruleDoc{{ID: "short", When: whenDoc{Hosts: []string{"open.example.com"}}, ExpiresAt: new(time.Now().Add(2 * time.Second))}}
	w.mustPush(doc)
	testkit.Eventually(t, "route with rule", func() bool { return w.relay.HasRoute("open.example.com") })
	visit := func() bool {
		resp, _, err := w.getVia(w.throughRelay(false, ""), "https://open.example.com/")
		return err == nil && resp.StatusCode == 200
	}
	if visit() {
		t.Fatal("rule did not apply")
	}
	testkit.Eventually(t, "relay rule expiry without another push", visit)
}

func TestTunnelStartRecovery(t *testing.T) {
	supervisor := newTunnels("example.com", &certs{})
	supervisor.serve = func(net.Listener) {}
	var routes atomic.Pointer[routing]
	configure := func(key string, open bool) {
		rt := &routing{relay: &relayDoc{Address: "127.0.0.1:43010", Key: key}}
		routes.Store(rt)
		supervisor.kick()
		testkit.Eventually(t, "tunnel configuration", func() bool { return supervisor.open() == open })
		status := supervisor.status(rt)
		if status.Closed == nil || status.Dropped == nil {
			t.Fatal(status)
		}
	}
	go supervisor.run(t.Context(), &routes)
	configure(strings.Repeat("a", 32), true)
	configure("short", false)
	configure(strings.Repeat("b", 32), true)
}

// Home applies its own decision to relayed connections, whatever the relay does.
func TestRelayGate(t *testing.T) {
	var g relayGate
	admit := func() (net.Conn, net.Conn) {
		here, there := net.Pipe()
		t.Cleanup(func() { there.Close() })
		return g.admit(here), there
	}
	ended := func(there net.Conn) bool {
		there.SetReadDeadline(time.Now().Add(time.Second))
		_, err := there.Read(make([]byte, 1))
		return err != nil && !errors.Is(err, os.ErrDeadlineExceeded)
	}
	if v, there := admit(); v != nil || !ended(there) {
		t.Fatal("admitted before a decision")
	}
	g.set(admission{Limit: 2})
	first, _ := admit()
	second, kept := admit()
	if v, there := admit(); first == nil || second == nil || v != nil || !ended(there) {
		t.Fatal("limit of 2 not applied")
	}
	first.Close()
	first.Close()
	third, last := admit()
	if third == nil {
		t.Fatal("a closed visitor kept its place")
	}
	g.set(admission{})
	if v, _ := admit(); v != nil || len(g.open) != 2 {
		t.Fatal("draining admitted someone or ended someone", len(g.open))
	}
	g.set(admission{Close: true})
	if !ended(kept) || !ended(last) || len(g.open) != 0 {
		t.Fatal("Close left visitors connected")
	}
	if v, _ := admit(); v != nil {
		t.Fatal("admitted while closed")
	}
}

type fromAddr struct {
	net.Conn
	from string
}

func (c fromAddr) RemoteAddr() net.Addr {
	return net.TCPAddrFromAddrPort(netip.MustParseAddrPort(c.from))
}

func TestRelayGateCounts(t *testing.T) {
	var g relayGate
	g.set(admission{Limit: 4})
	var v, there net.Conn
	for _, from := range []string{"203.0.113.7:1", "203.0.113.7:2", "[::ffff:203.0.113.7]:3", "[2001:db8::1]:4"} {
		var here net.Conn
		here, there = net.Pipe()
		t.Cleanup(func() { there.Close() })
		if v = g.admit(fromAddr{here, from}); v == nil {
			t.Fatal("not admitted")
		}
	}
	if n := g.addresses(); n != 2 {
		t.Fatal("distinct addresses:", n)
	}
	go there.Write([]byte("abc"))
	if _, err := io.ReadFull(v, make([]byte, 3)); err != nil {
		t.Fatal(err)
	}
	go io.ReadFull(there, make([]byte, 5))
	v.Write([]byte("hello"))
	there.Close()
	v.Read(make([]byte, 1)) // an error adds nothing
	if in, out := g.in.Load(), g.out.Load(); in != 3 || out != 5 {
		t.Fatal("bytes in and out:", in, out)
	}
	g.set(admission{Close: true})
	if n := g.addresses(); n != 0 {
		t.Fatal("addresses after Close:", n)
	}
}

func TestAdmissionFollowsTheConfig(t *testing.T) {
	w := newWays(t, map[string][]string{"example.com": {goodCAA}})
	relayed := func() map[string]any {
		rs, _ := w.status()["relay"].(map[string]any)
		return rs
	}
	asked := func(key string, want any) func() bool {
		return func() bool {
			a, _ := relayed()["admission"].(map[string]any)
			return a[key] == want
		}
	}
	visit := func() bool {
		resp, _, err := w.getVia(w.throughRelay(false, ""), "https://open.example.com/")
		return err == nil && resp.StatusCode == 200
	}
	doc := w.doc("open.example.com")
	w.mustPush(doc)
	testkit.Eventually(t, "the relay's own slots as the limit", func() bool {
		return asked("limit", float64(tunnel.MaxSlots))() && relayed()["limit"] == float64(256) && visit()
	})
	if rs := relayed(); rs["seen_from"] != "127.0.0.1" || rs["bytes_in"].(float64) <= 0 || rs["bytes_out"].(float64) <= rs["bytes_in"].(float64)/100 {
		t.Fatal("after a visit, the relay's view of home and the bytes carried:", rs["seen_from"], rs["bytes_in"], rs["bytes_out"])
	}

	doc.Relay.Limit = new(0)
	w.mustPush(doc)
	testkit.Eventually(t, "draining", func() bool {
		return asked("limit", float64(0))() && relayed()["limit"] == float64(0) && w.relay.HasRoute("open.example.com")
	})
	if visit() {
		t.Fatal("admitted a visitor while draining")
	}

	// Internet off everywhere: Close, and no names.
	w.mustPush(w.doc())
	testkit.Eventually(t, "closed", func() bool { return asked("close", true)() && !w.relay.HasRoute("open.example.com") })
	if visit() || relayed()["connected"] != true {
		t.Fatal("Close let a visitor in, or took the control tunnel down")
	}

	doc.Relay.Limit = new(tunnel.MaxSlots + 1)
	if status, _ := w.push(doc); status == 200 {
		t.Fatal("accepted a limit over the protocol's maximum")
	}
	doc.Relay.Limit = nil
	w.mustPush(doc)
	testkit.Eventually(t, "open again", visit)
}
