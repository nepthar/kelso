package main

import (
	"context"
	"crypto/tls"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/nepthar/kelso/apps/kelso-gw/fe/testkit"
	"github.com/nepthar/kelso/bouncer/tunnel"
)

func TestRuleMatching(t *testing.T) {
	req := newRequest(netip.MustParseAddr("203.0.113.7"), "photos.example.com", "POST", "/wp-login.php", "Mozilla sqlmap/1.7")
	for _, c := range []struct {
		when whenDoc
		want bool
	}{
		{whenDoc{Addresses: []string{"203.0.113.0/24"}}, true},
		{whenDoc{Addresses: []string{"203.0.113.9/24"}}, true},
		{whenDoc{Addresses: []string{"203.0.113.7"}}, true},
		{whenDoc{Addresses: []string{"::ffff:203.0.113.7"}}, true},
		{whenDoc{Addresses: []string{"::ffff:203.0.113.0/120"}}, true},
		{whenDoc{Addresses: []string{"198.51.100.0/24", "203.0.113.7/32"}}, true},
		{whenDoc{Addresses: []string{"203.0.113.8"}}, false},
		{whenDoc{Addresses: []string{"2001:db8::/32"}}, false},
		{whenDoc{Hosts: []string{"photos.example.com"}}, true},
		{whenDoc{Hosts: []string{"example.com"}}, false},
		{whenDoc{Methods: []string{"GET", "POST"}}, true},
		{whenDoc{Methods: []string{"GET"}}, false},
		{whenDoc{Path: "/wp-", PathIs: "prefix"}, true},
		{whenDoc{Path: "/wp-", PathIs: "exact"}, false},
		{whenDoc{Path: "/wp-login.php", PathIs: "exact"}, true},
		{whenDoc{Path: "/WP-", PathIs: "prefix"}, true},
		{whenDoc{Path: "/%77p-login.php", PathIs: "exact"}, true},
		{whenDoc{Path: "/wp-login.php/", PathIs: "exact"}, false},
		{whenDoc{Path: "/wp-login.php?action=x", PathIs: "exact"}, false},
		{whenDoc{UserAgent: "SQLMap"}, true},
		{whenDoc{UserAgent: "curl"}, false},
		{whenDoc{Addresses: []string{"203.0.113.0/24"}, Hosts: []string{"photos.example.com"}, Methods: []string{"POST"}, Path: "/wp-", PathIs: "prefix", UserAgent: "sqlmap"}, true},
		{whenDoc{Addresses: []string{"203.0.113.0/24"}, Methods: []string{"GET"}}, false},
	} {
		w, err := compileWhen(c.when)
		if err != nil {
			t.Fatalf("%+v: %v", c.when, err)
		}
		if got := w.matches(req); got != c.want {
			t.Errorf("%+v: %v, want %v", c.when, got, c.want)
		}
	}

	// Every spelling an app reads as /wp-login.php is blocked.
	wp, _ := compileWhen(whenDoc{Path: "/wp-", PathIs: "prefix"})
	for _, target := range []string{"/%77p-login.php", "/WP-login.php", "/./wp-login.php", "/x/../wp-login.php", "/%2Fwp-login.php", "//wp-login.php", "/wp%2Dlogin.php"} {
		if !wp.matches(newRequest(req.addr, req.host, "GET", target, "")) {
			t.Errorf("%s got past /wp-", target)
		}
	}
	for _, target := range []string{"/wp", "/x/wp-login.php", "/wp/../x"} {
		if wp.matches(newRequest(req.addr, req.host, "GET", target, "")) {
			t.Errorf("%s matched /wp-", target)
		}
	}
	post, _ := compileWhen(whenDoc{Methods: []string{"POST"}})
	if !post.matches(newRequest(req.addr, req.host, "Post", "/", "")) {
		t.Error("Post got past a rule on POST")
	}
	cafe, _ := compileWhen(whenDoc{Path: "/café/", PathIs: "exact"})
	if !cafe.matches(newRequest(req.addr, req.host, "GET", "/caf%C3%A9/", "")) {
		t.Error("an encoded path missed its rule")
	}

	for _, bad := range []whenDoc{{}, {Hosts: []string{}}, {Methods: []string{}, Addresses: []string{}}, {Path: "wp-", PathIs: "prefix"}} {
		if _, err := compileWhen(bad); err == nil {
			t.Errorf("%+v was taken", bad)
		}
	}
}

func TestPlanRelay(t *testing.T) {
	now := time.Now()
	addrs := func(n int) []string {
		out := make([]string, n)
		for i := range out {
			out[i] = netip.AddrFrom4([4]byte{198, 51, byte(i / 256), byte(i)}).String()
		}
		return out
	}
	docs := []ruleDoc{
		{ID: "cut", When: whenDoc{Hosts: []string{"open.example.com", "lanonly.example.com", "open.example.com"}}},
		{ID: "elsewhere", When: whenDoc{Hosts: []string{"lanonly.example.com"}}},
		{ID: "path", When: whenDoc{Hosts: []string{"open.example.com"}, Path: "/wp-", PathIs: "prefix"}},
		{ID: "expired", When: whenDoc{Addresses: []string{"203.0.113.7"}}, ExpiresAt: new(now.Add(-time.Second))},
		{ID: "ending", When: whenDoc{Addresses: []string{"203.0.113.7"}}, ExpiresAt: new(now.Add(500 * time.Millisecond))},
		{ID: "hour", When: whenDoc{Addresses: []string{"203.0.113.7"}}, ExpiresAt: new(now.Add(time.Hour))},
	}
	for i := range 4 {
		docs = append(docs, ruleDoc{ID: "big" + strconv.Itoa(i), When: whenDoc{Addresses: addrs(256 - i)}})
	}
	docs = append(docs, ruleDoc{ID: "no room", When: whenDoc{Addresses: addrs(6)}}, ruleDoc{ID: "fits", When: whenDoc{Addresses: addrs(4)}})
	for i := len(docs); i < 70; i++ {
		docs = append(docs, ruleDoc{ID: "n" + strconv.Itoa(i), When: whenDoc{Hosts: []string{"open.example.com"}}})
	}
	rules, err := compileRules(docs)
	if err != nil {
		t.Fatal(err)
	}
	p := planRelay(rules, []string{"open.example.com", "tlsapp.example.com"}, now)
	if err := (&tunnel.State{Filters: p.filters, Limit: 1}).Validate(); err != nil || len(p.filters) != tunnel.MaxFilters {
		t.Fatalf("%d filters: %v", len(p.filters), err)
	}
	if f := p.filters[0]; f.ID != "cut" || fmt.Sprint(f.Names) != "[open.example.com]" || f.CIDRs != nil {
		t.Errorf("first filter %+v", f)
	}
	if f := p.filters[1]; f.ID != "ending" || p.next != now.Add(500*time.Millisecond) || fmt.Sprint(f.CIDRs) != "[203.0.113.7/32]" {
		t.Errorf("next expiring filter %+v", f)
	}
	for id, want := range map[string]bool{"elsewhere": false, "path": false, "expired": false, "ending": true, "no room": false, "fits": true, "n68": false, "n69": false} {
		if got := slices.ContainsFunc(p.filters, func(f tunnel.Filter) bool { return f.ID == id }); got != want {
			t.Errorf("%s went to the relay: %v, want %v", id, got, want)
		}
	}
}

func TestAppLockdown(t *testing.T) {
	h := newHarness(t)
	doc := h.webDoc()
	doc.Hosts[2].App = "open"
	doc.Hosts[3].App = "open" // not offered
	now := time.Now().UTC()
	until := now.Add(time.Minute)
	doc.Lockdowns = map[string]time.Time{"open": until}
	for i := range tunnel.MaxFilters {
		doc.Rules = append(doc.Rules, ruleDoc{ID: fmt.Sprintf("r-%d", i), When: whenDoc{Addresses: []string{"192.0.2.1"}}})
	}
	h.mustPush(doc)
	rt := h.f.routing.Load()
	names := []string{"open.example.com", "lanonly.example.com", "paused.example.com"}
	filters := planRelay(rt.relayRules, names, now).filters
	if len(filters) != tunnel.MaxFilters {
		t.Fatalf("got %d filters, want %d", len(filters), tunnel.MaxFilters)
	}
	if f := filters[0]; !slices.Equal(f.Names, names[:2]) || len(f.CIDRs) != 0 {
		t.Fatalf("expected the lockdown first, got %+v", f)
	}
	for i, f := range filters[1:] {
		if f.ID != doc.Rules[i].ID {
			t.Fatalf("filter %d: got %s, want %s", i+1, f.ID, doc.Rules[i].ID)
		}
	}
	resp := h.web("203.0.113.7", names[0], "GET", "/", "")
	if n := len(h.main.take()) + len(h.echo.take()); resp.StatusCode != 429 || resp.Header.Get("Retry-After") == "" || n != 0 {
		t.Fatalf("locked open route: got %d, and %d requests passed on", resp.StatusCode, n)
	}
	v := &visit{via: "direct", origin: "internet", host: names[0]}
	after := planRelay(rt.relayRules, names, until).filters
	if rt.keeps(v, now) || !rt.keeps(v, until) {
		t.Fatal("the gateway should allow the request only after the lockdown expires")
	}
	if len(after) != len(doc.Rules) || after[len(after)-1].ID != doc.Rules[len(doc.Rules)-1].ID {
		t.Fatal("the last ordinary filter should return when the lockdown expires")
	}
}

// web sends one request for host through the web gateway from client.
func (h *harness) web(client, host, method, path, userAgent string) *http.Response {
	h.t.Helper()
	if h.webClient == nil {
		tr := &http.Transport{
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, "tcp", h.proxy)
			},
			TLSClientConfig: &tls.Config{InsecureSkipVerify: true, ServerName: serverName},
			TLSNextProto:    map[string]func(string, *tls.Conn) http.RoundTripper{},
		}
		h.webClient = &http.Client{
			Transport:     tr,
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		}
		h.t.Cleanup(tr.CloseIdleConnections)
	}
	req, err := http.NewRequest(method, "https://"+host+path, nil)
	if err != nil {
		h.t.Fatal(err)
	}
	req.Header.Set("CF-Connecting-IP", client)
	req.Header.Set("User-Agent", userAgent)
	resp, err := h.webClient.Do(req)
	if err != nil {
		h.t.Fatal(err)
	}
	io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	return resp
}

func (h *harness) ruleStatus(id string) map[string]any {
	h.t.Helper()
	_, status := h.controlCall("GET", "/status", nil)
	rules, _ := status["rules"].([]any)
	for _, r := range rules {
		if m := r.(map[string]any); m["id"] == id {
			return m
		}
	}
	return nil
}

func (h *harness) webDoc(rules ...ruleDoc) configDoc {
	doc := h.baseline()
	doc.Hosts[1].Internet, doc.Hosts[2].Internet = true, true
	doc.Connectors = []connectorDoc{{Name: "cloudflare", ServerName: serverName, Peer: sourcePeer, AddressHeader: "CF-Connecting-IP"}}
	doc.Rules = rules
	return doc
}

func TestRulesBlockOnlyInternetVisitors(t *testing.T) {
	t.Parallel()
	h := newHarness(t)
	everything := whenDoc{Path: "/", PathIs: "prefix"}
	h.mustPush(h.webDoc(ruleDoc{ID: "r-net", When: whenDoc{Addresses: []string{"203.0.113.0/24"}, Hosts: []string{"open.example.com"}}},
		ruleDoc{ID: "r-all", When: everything, ExpiresAt: new(time.Now().Add(time.Hour))}))

	sni := serverName
	resp, _, _, br := h.exchange("source", &sni, "GET /blocked HTTP/1.1\r\nHost: open.example.com\r\nCF-Connecting-IP: 203.0.113.7\r\nConnection: close\r\n\r\n")
	body, _ := io.ReadAll(io.LimitReader(br, resp.ContentLength))
	if resp.StatusCode != 403 || string(body) != "Forbidden\n" {
		t.Errorf("blocked: %d %q", resp.StatusCode, body)
	}
	if e := h.recentFor("/blocked"); e["rule"] != "r-net" || e["status"] != 403.0 {
		t.Errorf("recorded as %v", e)
	}
	if s := h.ruleStatus("r-net"); s["hits"] != 1.0 || s["last"] == nil {
		t.Errorf("status %v", s)
	}
	if s := h.ruleStatus("r-all"); s["hits"] != 0.0 || s["last"] != nil {
		t.Errorf("status %v", s)
	}
	h.mustPush(h.webDoc(ruleDoc{ID: "r-new", When: whenDoc{UserAgent: "nothing sends this"}},
		ruleDoc{ID: "r-net", When: whenDoc{Addresses: []string{"203.0.113.0/24"}, Hosts: []string{"open.example.com"}}},
		ruleDoc{ID: "r-all", When: everything, ExpiresAt: new(time.Now().Add(time.Hour))}))
	if s := h.ruleStatus("r-net"); s["hits"] != 1.0 || s["last"] == nil {
		t.Errorf("after another push: %v", s)
	}
	_, rows := h.controlCall("POST", "/drain", map[string]string{"ack": ""})
	if !strings.Contains(fmt.Sprint(rows["rows"]), "class:4xx client:203.0.113.7 count:1") {
		t.Errorf("totals %v", rows)
	}

	if n := len(h.main.take()); n != 0 {
		t.Errorf("blocked requests reached the controller %d times", n)
	}
	if resp, _ := h.get("https://open.example.com/lan"); resp.StatusCode != 200 {
		t.Errorf("a LAN visitor: %d", resp.StatusCode)
	}
	if resp, _, _, _ := h.exchange("admin", nil, "GET /admin HTTP/1.1\r\nHost: home.example.com\r\nX-Forwarded-For: 203.0.113.7\r\nConnection: close\r\n\r\n"); resp.StatusCode != 200 {
		t.Errorf("the admin listener: %d", resp.StatusCode)
	}
	if n := len(h.echo.take()) + len(h.adminSrv.take()); n != 2 {
		t.Errorf("%d requests reached the app and the admin page, want 2", n)
	}
	if auth := one(t, h.main); auth.Server != "auth" || headerValue(auth.Headers, "X-Forwarded-URI") != "/lan" {
		t.Errorf("unexpected authorization: %v", auth)
	}

	h.mustPush(h.webDoc(ruleDoc{ID: "r-soon", When: everything, ExpiresAt: new(time.Now().Add(300 * time.Millisecond))}))
	if resp := h.web("198.51.100.4", "open.example.com", "GET", "/soon", ""); resp.StatusCode != 403 {
		t.Errorf("before expiry: %d", resp.StatusCode)
	}
	testkit.Eventually(t, "the rule expiring without a push", func() bool {
		return h.web("198.51.100.4", "open.example.com", "GET", "/soon", "").StatusCode == 200
	})
	// A rule that left keeps reporting its count for a while.
	if s := h.ruleStatus("r-net"); s == nil {
		t.Error("an ended rule lost its count at once")
	}
}

func TestRulesSkipVisitorsThroughDockersPortMapping(t *testing.T) {
	h := newHarness(t, func(f *Frontend) { f.gateways = map[netip.Addr]bool{netip.MustParseAddr("127.0.0.1"): true} })
	doc := h.webDoc(ruleDoc{ID: "r-all", When: whenDoc{Path: "/", PathIs: "prefix"}})
	h.mustPush(doc)
	if resp, _ := h.get("https://open.example.com/mapped"); resp.StatusCode != 200 {
		t.Errorf("a visitor through the port mapping: %d", resp.StatusCode)
	}
	if e := h.recentFor("/mapped"); e["origin"] != "internet" || e["blockable"] != false {
		t.Errorf("recorded as %v", e)
	}
	if resp := h.web("203.0.113.7", "open.example.com", "GET", "/web", ""); resp.StatusCode != 403 {
		t.Errorf("through the web gateway: %d", resp.StatusCode)
	}
	if e := h.recentFor("/web"); e["blockable"] != true {
		t.Errorf("recorded as %v", e)
	}
	if _, p := h.controlCall("POST", "/rules/preview", map[string]any{"when": whenDoc{Path: "/", PathIs: "prefix"}}); p["examined"] != 1.0 || p["matched"] != 1.0 {
		t.Errorf("preview %v", p)
	}
}

func TestPreviewAgreesWithEnforcement(t *testing.T) {
	t.Parallel()
	type sent struct{ client, host, method, path, ua string }
	var visits []sent
	for i, client := range []string{"203.0.113.7", "203.0.113.8", "198.51.100.4", "2001:db8::9"} {
		for _, method := range []string{"GET", "POST"} {
			for _, path := range []string{"/", "/wp-login.php", "/wp-", "/fa/401/x", "/.kelso/x"} {
				host := "open.example.com"
				if strings.HasPrefix(path, "/fa/") {
					host = "lanonly.example.com"
				}
				visits = append(visits, sent{client, host, method, path, []string{"curl/8", "Mozilla sqlmap", strings.Repeat("a", 199) + " zzbad"}[i%3]})
			}
		}
	}
	// replay sends every visit, and one from the LAN, and returns what /recent
	// recorded of them.
	replay := func(h *harness) []map[string]any {
		_, before := h.controlCall("GET", "/recent", nil)
		last := len(before["requests"].([]any))
		for _, v := range visits {
			h.web(v.client, v.host, v.method, v.path, v.ua)
		}
		h.get("https://open.example.com/wp-lan")
		_, after := h.controlCall("GET", "/recent", nil)
		var out []map[string]any
		for _, e := range after["requests"].([]any)[last:] {
			out = append(out, e.(map[string]any))
		}
		return out
	}
	for i, when := range []whenDoc{
		{Addresses: []string{"203.0.113.0/24"}},
		{Methods: []string{"POST"}, Path: "/wp-", PathIs: "prefix"},
		{Path: "/wp-", PathIs: "exact", UserAgent: "SQLMAP"},
		{Addresses: []string{"2001:db8::/32"}, Hosts: []string{"lanonly.example.com"}},
		{Path: "/fa/", PathIs: "prefix"},
		{UserAgent: "nothing sends this"},
		{UserAgent: "zzbad"},
		{Path: "/.kelso/x", PathIs: "exact"},
		{Path: "/.kelso/", PathIs: "exact"},
	} {
		h := newHarness(t)
		h.mustPush(h.webDoc())
		replay(h)
		code, p := h.controlCall("POST", "/rules/preview", map[string]any{"when": when})
		if code != 200 || p["examined"] != float64(len(visits)) || p["oldest"] == nil {
			t.Fatalf("%+v: %d %v", when, code, p)
		}
		// With rows, every request examined comes back with what it met, and
		// the ones marked are the ones counted.
		_, withRows := h.controlCall("POST", "/rules/preview", map[string]any{"when": when, "rows": 1000})
		rows, _ := withRows["rows"].([]any)
		marked, given := 0, 0
		for _, set := range []bool{len(when.Addresses) > 0, len(when.Hosts) > 0, len(when.Methods) > 0, when.Path != "", when.UserAgent != ""} {
			if set {
				given++
			}
		}
		for _, row := range rows {
			row := row.(map[string]any)
			if met := len(row["met"].([]any)); (met == given) != row["match"].(bool) {
				t.Errorf("%+v: met %v of %d but match is %v", when, row["met"], given, row["match"])
			}
			if row["match"] == true {
				marked++
			}
		}
		if len(rows) != len(visits) || float64(marked) != p["matched"] || withRows["matched"] != p["matched"] {
			t.Errorf("%+v: %d rows with %d marked, for %v matched of %d", when, len(rows), marked, p["matched"], len(visits))
		}
		// Asked for fewer, only the newest are examined and counted.
		_, few := h.controlCall("POST", "/rules/preview", map[string]any{"when": when, "rows": 3})
		newest := 0
		for _, row := range rows[:3] {
			if row.(map[string]any)["match"] == true {
				newest++
			}
		}
		if got, _ := few["rows"].([]any); fmt.Sprint(got) != fmt.Sprint(rows[:3]) || few["examined"] != 3.0 || few["matched"] != float64(newest) {
			t.Errorf("%+v: rows 3 gave %d rows, %v matched of %v", when, len(got), few["matched"], few["examined"])
		}
		id := "r-" + strconv.Itoa(i)
		h.mustPush(h.webDoc(ruleDoc{ID: id, When: when}))
		blocked, addrs, hosts := 0, map[any]bool{}, map[string]any{}
		for _, e := range replay(h) {
			if e["rule"] == id {
				blocked++
				addrs[e["client"]] = true
				n, _ := hosts[e["host"].(string)].(float64)
				hosts[e["host"].(string)] = n + 1
			} else if e["rule"] != "" {
				t.Errorf("%+v: %v", when, e)
			}
		}
		if p["matched"] != float64(blocked) || p["addresses"] != float64(len(addrs)) || fmt.Sprint(p["hosts"]) != fmt.Sprint(hosts) {
			t.Errorf("%+v: preview %v, enforcing blocked %d from %d addresses, %v", when, p, blocked, len(addrs), hosts)
		}
		if s := p["sample"].([]any); len(s) != min(blocked, 20) {
			t.Errorf("%+v: %d in the sample", when, len(s))
		}
		if when.Path == "/fa/" && (p["answered"] != 0.0 || blocked == 0) {
			t.Errorf("answered counts denied requests: %v", p)
		}
		if when.Path == "/.kelso/x" && blocked == 0 {
			t.Errorf("expected /.kelso/x rule to match /.kelso/x visits")
		}
		if when.Path == "/.kelso/" && when.PathIs == "exact" && blocked != 0 {
			t.Errorf("redacted /.kelso/ must not match exact /.kelso/x: blocked=%d", blocked)
		}
	}
	h := newHarness(t)
	h.mustPush(h.webDoc())
	// No condition yet: the rows alone, with nothing marked.
	h.web("203.0.113.7", "open.example.com", "GET", "/", "curl/8")
	code, none := h.controlCall("POST", "/rules/preview", map[string]any{"when": whenDoc{}, "rows": 1})
	if rows, _ := none["rows"].([]any); code != 200 || len(rows) != 1 || none["matched"] != 0.0 || rows[0].(map[string]any)["match"] != false {
		t.Errorf("rows with no condition: %d %v", code, none)
	}
	for _, body := range []any{
		map[string]any{"when": whenDoc{}},
		map[string]any{"when": map[string]any{"regex": ".*"}, "rows": 5},
		map[string]any{"when": whenDoc{Path: "/", PathIs: "prefix"}, "rows": 1001},
		map[string]any{"when": whenDoc{Path: "/", PathIs: "prefix"}, "rows": -1},
		map[string]any{"when": whenDoc{Path: "/", PathIs: "prefix"}, "rows": true},
		map[string]any{"when": whenDoc{}, "rows": 0},
		map[string]any{"when": map[string]any{"hosts": []string{}}},
		map[string]any{"when": map[string]any{"regex": ".*"}},
		map[string]any{"when": whenDoc{Path: "/", PathIs: "prefix"}, "show": "some"},
		map[string]any{},
		"not json",
	} {
		if code, out := h.controlCall("POST", "/rules/preview", body); code != 400 || out["error"] == "" {
			t.Errorf("%v: %d %v", body, code, out)
		}
	}
}

func TestRulesAtTheRelay(t *testing.T) {
	t.Parallel()
	w := newWays(t)
	doc := w.doc("open.example.com", "tlsapp.example.com")
	doc.Rules = []ruleDoc{
		{ID: "r-relayed", When: whenDoc{Addresses: []string{"127.0.0.1"}, Hosts: []string{"tlsapp.example.com", "lanonly.example.com"}}},
		{ID: "r-path", When: whenDoc{Hosts: []string{"open.example.com"}, Path: "/wp-", PathIs: "prefix"}},
		{ID: "r-lan-only", When: whenDoc{Hosts: []string{"lanonly.example.com"}}},
	}
	w.mustPush(doc)
	testkit.Eventually(t, "the route", func() bool { return w.relay.HasRoute("tlsapp.example.com") })
	if _, _, err := w.getVia(w.throughRelay(false, ""), "https://tlsapp.example.com/"); err == nil {
		t.Error("the relay passed on a visitor its filter drops")
	}
	testkit.Eventually(t, "the relay counting the drop", func() bool { return w.ruleStatus("r-relayed")["hits"] == 1.0 })
	if resp, _, err := w.getVia(w.throughRelay(false, ""), "https://open.example.com/wp-admin"); err != nil || resp.StatusCode != 403 {
		t.Errorf("a rule kept home, through the relay: %v %v", resp, err)
	}
	if s := w.ruleStatus("r-path"); s["hits"] != 1.0 {
		t.Errorf("r-path %v", s)
	}
	doc.Rules = append(doc.Rules, ruleDoc{ID: "r-later", When: whenDoc{Hosts: []string{"open.example.com"}}})
	w.mustPush(doc)
	testkit.Eventually(t, "a rule added to an open tunnel", func() bool {
		_, _, err := w.getVia(w.throughRelay(false, ""), "https://open.example.com/")
		return err != nil // the frontend would answer 403
	})
	// Only home handles expiry.
	doc.Rules = []ruleDoc{{ID: "r-far", When: whenDoc{Hosts: []string{"tlsapp.example.com"}}, ExpiresAt: new(time.Now().AddDate(200, 0, 0))}}
	w.mustPush(doc)
	testkit.Eventually(t, "the replacement state", func() bool {
		resp, _, err := w.getVia(w.throughRelay(false, ""), "https://open.example.com/")
		return err == nil && resp.StatusCode == 200
	})
	if resp, _, err := w.getVia(w.throughRelay(false, ""), "https://tlsapp.example.com/"); err == nil {
		t.Errorf("the relay should enforce even a long-lived filter: %v %v", resp, err)
	}
	if resp, _ := w.get("https://tlsapp.example.com/lan"); resp.StatusCode != 200 {
		t.Errorf("a LAN visitor: %d", resp.StatusCode)
	}
}

func TestPlanRelayFitsAllFilters(t *testing.T) {
	var names []string
	for i := range 30 {
		names = append(names, fmt.Sprintf("service-%02d-long-subdomain.example.com", i))
	}
	var rules []*rule
	for i := range tunnel.MaxFilters {
		w, err := compileWhen(whenDoc{Hosts: names})
		if err != nil {
			t.Fatal(err)
		}
		rules = append(rules, &rule{id: fmt.Sprintf("r-%02d", i), when: w})
	}
	now := time.Now()
	p := planRelay(rules, names, now)
	if len(p.filters) != tunnel.MaxFilters {
		t.Fatalf("expected all filters to fit, got %d filters", len(p.filters))
	}
	var buf strings.Builder
	reg := tunnel.State{Names: names, Filters: p.filters, Limit: 1}
	if err := tunnel.WriteMessage(&buf, reg); err != nil {
		t.Fatalf("planned registration exceeded WriteMessage limit: %v", err)
	}
}

// internetDoc serves every way in to the internet, with guarded apps offered.
func (h *harness) internetDoc(rules ...ruleDoc) configDoc {
	doc := h.webDoc(rules...)
	doc.Hosts[0].Internet = true // and with it the sign-in host
	return doc
}

func TestWhatCountsTowardALockdown(t *testing.T) {
	t.Parallel()
	h := newHarness(t)
	doc := h.internetDoc(ruleDoc{ID: "r-1", When: whenDoc{Path: "/blocked", PathIs: "prefix"}})
	doc.Lockdowns = map[string]time.Time{"lanonly": time.Now().Add(time.Minute)}
	h.mustPush(doc)
	const none = "map[]"
	for i, c := range []struct {
		what, host, path, want string
		own                    int
	}{
		{"an answer", "open.example.com", "/", none, 0},
		{"the app's 401", "open.example.com", "/answer/401/", "map[open:1]", 0},
		{"the app's 403", "open.example.com", "/answer/403/", "map[open:1]", 0},
		{"the app's 429", "open.example.com", "/answer/429/", "map[open:1]", 0},
		{"the app's 404", "open.example.com", "/answer/404/", none, 0},
		{"an app sending the header", "open.example.com", "/answer/200/1", none, 0},
		{"an app saying not to count", "open.example.com", "/answer/401/0", "map[open:1]", 0},
		{"no cookie", "gated.example.com", "/fa/401/x", none, 1},
		{"over a login limit", "gated.example.com", "/fa/429/x", none, 1},
		{"a token the app refuses", "gated.example.com", "/fa/refused-token/x", "map[gated:1]", 0},
		{"a login path", "gated.example.com", "/fa/login/x", "map[gated:1]", 0},
		{"a login path the app refuses", "gated.example.com", "/fa/login/answer/401/", "map[gated:1]", 0},
		{"a lockdown the frontend has not heard of", "gated.example.com", "/fa/lockdown/x", none, 0},
		{"a wrong password", "home.example.com", "/answer/401/1", "map[sign-in:1]", 0},
		{"a form from another site", "home.example.com", "/answer/403/", none, 1},
		{"sign-in locked down", "home.example.com", "/answer/429/0", none, 0},
		{"what a rule blocks", "open.example.com", "/blocked", none, 0},
		{"an app locked down", "lanonly.example.com", "/", none, 0},
		{"a host not served", "nope.example.com", "/", none, 1},
	} {
		addr := netip.AddrFrom4([4]byte{203, 0, byte(i), 1})
		resp := h.web(addr.String(), c.host, "GET", c.path, "")
		if c.host != "open.example.com" && resp.Header.Get(countHeader) != "" {
			t.Errorf("%s: the visitor saw the controller's verdict", c.what)
		}
		_, out := h.controlCall("POST", "/drain", map[string]string{"ack": ""})
		if got := fmt.Sprint(out["denied"]); got != c.want {
			t.Errorf("%s counted %s toward lockdowns, want %s", c.what, got, c.want)
		}
		h.f.denials.mu.Lock()
		if got := h.f.denials.own[netip.PrefixFrom(addr, 32)]; got != c.own {
			t.Errorf("%s counted %d against its address, want %d", c.what, got, c.own)
		}
		h.f.denials.mu.Unlock()
	}
	h.get("https://open.example.com/answer/401/")
	if _, out := h.controlCall("POST", "/drain", map[string]string{"ack": ""}); fmt.Sprint(out["denied"]) != none {
		t.Errorf("the LAN counted %v", out["denied"])
	}

	_, recent := h.controlCall("GET", "/recent?show=denied", nil)
	logins := 0
	for _, e := range recent["requests"].([]any) {
		if e := e.(map[string]any); e["path"] == "/fa/login/x" && e["status"] == 200.0 {
			logins++
		}
	}
	if logins != 1 {
		t.Errorf("a login request that counted is in Denied %d times", logins)
	}
}

func TestDeniedRequestsCountOnce(t *testing.T) {
	now := time.Now()
	var d denials
	add := func(n int, client, bucket, via string) {
		for range n {
			d.add(&entry{Status: 401, routed: true, Via: via, bucket: bucket, toApp: bucket != "", req: &request{addr: netip.MustParseAddr(client)}}, now)
		}
	}
	toward := func(what, want string) {
		t.Helper()
		if got := fmt.Sprint(d.take()); got != want {
			t.Errorf("%s: %s, want %s", what, got, want)
		}
	}
	shed := func(client string, want bool) {
		t.Helper()
		if got := !d.shedUntil(netip.MustParseAddr(client), now).IsZero(); got != want {
			t.Errorf("%s turned away: %v, want %v", client, got, want)
		}
	}

	add(15, "203.0.113.1", "a", "relay")
	add(15, "203.0.113.2", "b", "relay")
	add(5, "198.51.100.1", "a", "relay")
	toward("a /24 has one share", "map[a:20 b:5]")
	for i := range 30 {
		add(1, fmt.Sprintf("2001:db8:0:%x::1", i), "a", "relay")
	}
	toward("so has a /56", "map[a:20]")

	now = now.Add(shareWindow)
	add(netShare+shedAt-1, "203.0.113.1", "a", "relay")
	toward("a new share, and the rest its own", "map[a:20]")
	shed("203.0.113.1", false)
	add(1, "203.0.113.1", "a", "relay")
	shed("203.0.113.1", true)
	add(10*shedAt, "203.0.113.1", "", "relay") // already on their way
	shed("203.0.113.2", false)
	now = now.Add(shedFor)
	shed("203.0.113.1", false)

	add(shedAt-1, "203.0.113.3", "", "relay")
	now = now.Add(time.Minute)
	add(1, "203.0.113.3", "", "relay")
	shed("203.0.113.3", false)

	now = now.Add(time.Minute)
	add(shedAt/2, "2001:db8:1::1", "", "relay")
	add(shedAt/2, "2001:db8:1::2", "", "relay")
	shed("2001:db8:1::3", true) // one /64
	shed("2001:db8:1:1::1", false)
	for i := range 2 * shedAt / 5 {
		add(5, fmt.Sprintf("198.51.100.%d", i), "", "relay")
		add(5, fmt.Sprintf("2001:db8:2:%x::1", i), "", "relay")
	}
	shed("198.51.100.250", true)
	shed("198.51.101.1", false)
	shed("2001:db8:2:ff::1", true)
	shed("2001:db8:2:100::1", false)

	for _, proxy := range []string{"10.0.0.5", "127.0.0.1", "::1", "fe80::1", "fd00::1", "100.64.0.5"} {
		add(2*shedAt, proxy, "", "direct")
		add(2*shedAt, proxy, "", "web")
		shed(proxy, false)
	}
	add(shedAt, "127.0.0.1", "", "relay")
	shed("127.0.0.1", true)

	d.take()
	now = now.Add(shareWindow)
	for i := range maxAddrs + 5 {
		add(1, netip.AddrFrom4([4]byte{byte(1 + i>>16), byte(i >> 8), byte(i), 1}).String(), "a", "relay")
	}
	toward("more networks than it keeps", fmt.Sprintf("map[a:%d]", maxAddrs))
}

func TestAnAddressIsTurnedAway(t *testing.T) {
	h := newHarness(t)
	h.mustPush(h.internetDoc())
	h.web("203.0.113.7", "open.example.com", "GET", "/before", "")
	for range shedAt {
		h.f.denials.add(&entry{Status: 401, Via: "web", req: &request{addr: netip.MustParseAddr("203.0.113.7")}}, time.Now())
	}
	h.echo.take()
	h.main.take()
	for _, host := range []string{"open.example.com", "gated.example.com", "home.example.com"} {
		resp := h.web("203.0.113.7", host, "GET", "/during", "")
		if after, _ := strconv.Atoi(resp.Header.Get("Retry-After")); resp.StatusCode != 429 || after < 1 || after > 60 {
			t.Errorf("%s: %d, Retry-After %q", host, resp.StatusCode, resp.Header.Get("Retry-After"))
		}
	}
	sni := serverName
	for accept, want := range map[string]string{"text/html": limitedPage + "\n", "*/*": ""} {
		resp, _, _, _ := h.exchange("source", &sni, "GET / HTTP/1.1\r\nHost: open.example.com\r\nCF-Connecting-IP: 203.0.113.7\r\nAccept: "+accept+"\r\nConnection: close\r\n\r\n")
		if body, _ := io.ReadAll(resp.Body); string(body) != want {
			t.Errorf("accepting %s: %q, want %q", accept, body, want)
		}
	}
	if n := len(h.echo.take()) + len(h.main.take()); n != 0 {
		t.Errorf("%d of its requests got past the frontend", n)
	}
	if h.recentFor("/before") == nil || h.recentFor("/during") != nil {
		t.Error("the requests before should be kept, and those turned away left out")
	}
	if resp := h.web("203.0.113.8", "open.example.com", "GET", "/", ""); resp.StatusCode != 200 {
		t.Errorf("a neighbour: %d", resp.StatusCode)
	}
	if resp, _ := h.get("https://open.example.com/"); resp.StatusCode != 200 {
		t.Errorf("the LAN: %d", resp.StatusCode)
	}
}

func TestInactiveAddressOnLAN(t *testing.T) {
	h := newHarness(t)
	doc := h.baseline()
	doc.Hosts[1].Blocked = true
	h.mustPush(doc)
	resp, body := h.get("https://open.example.com/", "Accept", "text/html")
	if resp.StatusCode != 403 || body != "Forbidden\n" || len(h.main.take())+len(h.echo.take()) != 0 {
		t.Fatalf("blocked address: %d %q", resp.StatusCode, body)
	}
}

func TestPausedIsRefusedHere(t *testing.T) {
	h := newHarness(t)
	h.mustPush(h.baseline())
	for _, c := range []struct{ path, accept, want string }{
		{"/", "", ""},
		{"/", "text/html", "Forbidden\n"},
		{"/.kelso/open", "text/html", "Forbidden\n"},
	} {
		if resp, body := h.get("https://paused.example.com"+c.path, "Accept", c.accept); resp.StatusCode != 403 || body != c.want {
			t.Errorf("%s accepting %q: %d %q", c.path, c.accept, resp.StatusCode, body)
		}
	}
	if n := len(h.main.take()) + len(h.echo.take()); n != 0 {
		t.Errorf("%d requests reached the controller or an app", n)
	}
}

func TestInternetOffLooksLikeAnUnknownHost(t *testing.T) {
	h := newHarness(t, func(f *Frontend) { f.gateways = map[netip.Addr]bool{netip.MustParseAddr("127.0.0.1"): true} })
	doc := h.baseline()
	doc.Hosts[0].Internet = true
	doc.Hosts[1].Blocked = true
	h.mustPush(doc)
	for _, host := range []string{"unknown", "lanonly", "paused", "open"} {
		for _, c := range []struct{ accept, want string }{{"", ""}, {"text/html", "404 page not found\n"}} {
			resp, body := h.get("https://"+host+".example.com/", "Accept", c.accept)
			if resp.StatusCode != 404 || body != c.want {
				t.Errorf("%s accepting %q: %d %q", host, c.accept, resp.StatusCode, body)
			}
		}
	}
	if n := len(h.main.take()) + len(h.echo.take()); n != 0 {
		t.Errorf("%d requests reached the controller or an app", n)
	}
}

func TestRecentLateRefusals(t *testing.T) {
	var r ring
	first := &entry{Time: time.Unix(1, 0), Status: 200}
	latest := &entry{Time: time.Unix(3, 0), Status: 403}
	late := &entry{Time: time.Unix(2, 0), Refusal: "full"}
	same := &entry{Time: late.Time, Refusal: "full"}
	for _, e := range []*entry{first, latest, late, same} {
		r.add(e)
	}
	for _, show := range []string{showAll, showDenied} {
		got := r.snapshot(show, 3)
		if len(got) != 3 || got[0] != late || got[1] != same || got[2] != latest {
			t.Fatalf("%s: %v", show, got)
		}
	}
	if got := r.snapshot(showAllowed, 3); len(got) != 1 || got[0] != first {
		t.Fatal(got)
	}
}

func TestRecentKeepsDeniedApart(t *testing.T) {
	var r ring
	for i := range 2*ringSize + 10 {
		e := &entry{Time: time.Unix(int64(i+1), 0), Status: 200, routed: true}
		if i < 10 {
			e.Status = 401
		}
		r.add(e)
	}
	for _, c := range []struct {
		show        string
		limit, n    int
		first, last int64
	}{
		{showAll, ringSize, ringSize, ringSize + 11, 2*ringSize + 10},
		{showAllowed, ringSize, ringSize, ringSize + 11, 2*ringSize + 10},
		{showDenied, ringSize, 10, 1, 10},
		{showDenied, 3, 3, 8, 10},
		{showAll, 2 * ringSize, ringSize + 10, 1, 2*ringSize + 10},
	} {
		got := r.snapshot(c.show, c.limit)
		if len(got) != c.n || got[0].Time.Unix() != c.first || got[len(got)-1].Time.Unix() != c.last {
			t.Errorf("%s limit %d: %d requests, want %d from %d to %d", c.show, c.limit, len(got), c.n, c.first, c.last)
		}
	}
	for status, want := range map[int]bool{200: false, 302: false, 401: true, 403: true, 404: false, 429: true, 502: false} {
		if e := (&entry{Status: status, routed: true}); e.denied() != want {
			t.Errorf("an app's %d: denied is %v", status, !want)
		}
	}
	if !(&entry{Status: 404}).denied() || (&entry{Status: 503}).denied() {
		t.Error("a host the gateway does not serve is denied, and starting up is not")
	}
	r = ring{}
	r.add(&entry{Status: 200, routed: true, guess: true, req: &request{}})
	for _, show := range []string{showAll, showAllowed, showDenied} {
		if n := len(r.snapshot(show, ringSize)); n != 1 {
			t.Errorf("%s has a login request that counted %d times", show, n)
		}
	}

	h := newHarness(t)
	for _, query := range []string{"show=some", "limit=0", "limit=-1", "limit=x"} {
		if code, _ := h.controlCall("GET", "/recent?"+query, nil); code != 400 {
			t.Errorf("%s: %d", query, code)
		}
	}
	h.mustPush(h.webDoc())
	h.web("203.0.113.1", "open.example.com", "GET", "/", "")
	h.web("203.0.113.1", "nope.example.com", "GET", "/", "")
	for show, want := range map[string]float64{"": 2, showAll: 2, showDenied: 1} {
		if _, p := h.controlCall("POST", "/rules/preview", map[string]any{"when": whenDoc{Path: "/", PathIs: "prefix"}, "show": show}); p["examined"] != want {
			t.Errorf("a preview of %q examined %v, want %v", show, p["examined"], want)
		}
	}
}

// The relay's last drops for a rule arrive after the rule has left the config.
func TestRetiredRuleKeepsCounting(t *testing.T) {
	now := time.Now()
	hits := func(rt *routing, at time.Time) map[string]int64 {
		out := map[string]int64{}
		for _, r := range rt.counting(at) {
			out[r.id] = r.count.hits.Load()
		}
		return out
	}
	first := &routing{rules: []*rule{{id: "a", count: &ruleCount{}}}}
	first.rules[0].count.add(3, now)
	gone := &routing{}
	gone.carry(first, now)
	f := &Frontend{}
	f.routing.Store(gone)
	f.relayDropped("a", 2)
	f.relayDropped("never", 1)
	if got := hits(gone, now); len(got) != 1 || got["a"] != 5 || f.blocked.Load() != 2 {
		t.Fatal(got)
	}
	// It stops counting on time, with no further config.
	if got := hits(gone, now.Add(retiredFor+time.Second)); len(got) != 0 {
		t.Fatal("kept a retired rule for good", got)
	}
	back := &routing{rules: []*rule{{id: "a", count: &ruleCount{}}}}
	back.carry(gone, now.Add(time.Minute))
	if got := hits(back, now); len(back.retired) != 0 || got["a"] != 5 {
		t.Fatal("a returning rule lost its count", got)
	}
	// A retired rule keeps the time it left across further configs.
	later := &routing{}
	later.carry(gone, now.Add(time.Minute))
	if len(later.retired) != 1 || !later.retired[0].left.Equal(gone.retired[0].left) {
		t.Fatal("a later config renewed a retired rule")
	}
}
