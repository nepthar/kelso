package main

import (
	"net"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nepthar/kelso/apps/kelso-gw/fe/testkit"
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
