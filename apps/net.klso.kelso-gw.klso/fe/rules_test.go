package main

import (
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/netip"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/nepthar/kelso/bouncer/testkit"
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
	docs = append(docs, ruleDoc{ID: "no room", When: whenDoc{Addresses: addrs(6)}}, ruleDoc{ID: "fits", When: whenDoc{Addresses: addrs(5)}})
	for i := len(docs); i < 70; i++ {
		docs = append(docs, ruleDoc{ID: "n" + strconv.Itoa(i), When: whenDoc{Hosts: []string{"open.example.com"}}})
	}
	rules, err := compileRules(docs)
	if err != nil {
		t.Fatal(err)
	}
	p := planRelay(rules, []string{"open.example.com", "tlsapp.example.com"}, now)
	if err := (&tunnel.Registration{Filters: p.timed(now)}).Validate(); err != nil || len(p.filters) != tunnel.MaxFilters {
		t.Fatalf("%d filters: %v", len(p.filters), err)
	}
	if f := p.filters[0]; f.ID != "cut" || fmt.Sprint(f.Names) != "[open.example.com]" || f.CIDRs != nil {
		t.Errorf("first filter %+v", f)
	}
	if f := p.timed(now)[1]; f.ID != "hour" || f.ExpiresIn != 3600 || fmt.Sprint(f.CIDRs) != "[203.0.113.7/32]" {
		t.Errorf("second filter %+v", f)
	}
	for id, want := range map[string]bool{"elsewhere": false, "path": false, "expired": false, "ending": false, "no room": false, "fits": true, "n68": true, "n69": false} {
		if got := slices.ContainsFunc(p.filters, func(f tunnel.Filter) bool { return f.ID == id }); got != want {
			t.Errorf("%s went to the relay: %v, want %v", id, got, want)
		}
	}
}

func TestAppLockdown(t *testing.T) {
	h := newHarness(t)
	doc := h.webDoc()
	doc.DirectInternet = true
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
	filters := planRelay(rt.relayRules, names, now).timed(now)
	if len(filters) != tunnel.MaxFilters {
		t.Fatalf("got %d filters, want %d", len(filters), tunnel.MaxFilters)
	}
	if f := filters[0]; !slices.Equal(f.Names, names[:2]) || f.ExpiresIn != 60 || len(f.CIDRs) != 0 {
		t.Fatalf("expected the lockdown first, got %+v", f)
	}
	for i, f := range filters[1:] {
		if f.ID != doc.Rules[i].ID {
			t.Fatalf("filter %d: got %s, want %s", i+1, f.ID, doc.Rules[i].ID)
		}
	}
	resp := h.web("203.0.113.7", names[0], "GET", "/fa/429/x", "")
	if calls := h.main.take(); resp.StatusCode != 429 || len(calls) != 1 || calls[0].Server != "auth" || len(h.echo.take()) != 0 {
		t.Fatalf("locked open route: got %d, want a refusal from /forward-auth", resp.StatusCode)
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
	return h.fromConnector(serverName, method+" "+path+" HTTP/1.1\r\nHost: "+host+"\r\nCF-Connecting-IP: "+client+
		"\r\nUser-Agent: "+userAgent+"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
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
	doc.Connectors = []connectorDoc{{Name: "cloudflare", ServerName: serverName, AddressHeader: "CF-Connecting-IP"}}
	doc.Rules = rules
	return doc
}

func TestRulesBlockOnlyInternetVisitors(t *testing.T) {
	h := newHarness(t)
	everything := whenDoc{Path: "/", PathIs: "prefix"}
	h.mustPush(h.webDoc(ruleDoc{ID: "r-net", When: whenDoc{Addresses: []string{"203.0.113.0/24"}, Hosts: []string{"open.example.com"}}},
		ruleDoc{ID: "r-all", When: everything, ExpiresAt: new(time.Now().Add(time.Hour))}))

	sni := serverName
	resp, _, _, br := h.exchange("visitors", &sni, "GET /blocked HTTP/1.1\r\nHost: open.example.com\r\nCF-Connecting-IP: 203.0.113.7\r\nConnection: close\r\n\r\n")
	body, _ := io.ReadAll(io.LimitReader(br, resp.ContentLength))
	if resp.StatusCode != 403 || string(body) != "This gateway is not accepting this request.\n" {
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

	if resp, _ := h.get("https://open.example.com/lan"); resp.StatusCode != 200 {
		t.Errorf("a LAN visitor: %d", resp.StatusCode)
	}
	if resp, _, _, _ := h.exchange("admin", nil, "GET /admin HTTP/1.1\r\nHost: home.example.com\r\nX-Forwarded-For: 203.0.113.7\r\nConnection: close\r\n\r\n"); resp.StatusCode != 200 {
		t.Errorf("the admin listener: %d", resp.StatusCode)
	}
	if n := len(h.echo.take()) + len(h.adminSrv.take()); n != 2 {
		t.Errorf("%d requests reached the app and the admin page, want 2", n)
	}
	if n := len(h.main.take()); n != 0 {
		t.Errorf("a blocked request reached /forward-auth or the controller %d times", n)
	}

	h.mustPush(h.webDoc(ruleDoc{ID: "r-soon", When: everything, ExpiresAt: new(time.Now().Add(300 * time.Millisecond))}))
	if resp := h.web("198.51.100.4", "open.example.com", "GET", "/soon", ""); resp.StatusCode != 403 {
		t.Errorf("before expiry: %d", resp.StatusCode)
	}
	testkit.Eventually(t, "the rule expiring without a push", func() bool {
		return h.web("198.51.100.4", "open.example.com", "GET", "/soon", "").StatusCode == 200
	})
	if s := h.ruleStatus("r-net"); s != nil {
		t.Errorf("an ended rule is still listed: %v", s)
	}
}

func TestRulesSkipVisitorsThroughDockersPortMapping(t *testing.T) {
	h := newHarness(t, func(f *Frontend) { f.gateways = map[netip.Addr]bool{netip.MustParseAddr("127.0.0.1"): true} })
	doc := h.webDoc(ruleDoc{ID: "r-all", When: whenDoc{Path: "/", PathIs: "prefix"}})
	doc.DirectInternet = true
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
	for _, body := range []any{
		map[string]any{"when": whenDoc{}},
		map[string]any{"when": map[string]any{"hosts": []string{}}},
		map[string]any{"when": map[string]any{"regex": ".*"}},
		map[string]any{},
		"not json",
	} {
		if code, out := h.controlCall("POST", "/rules/preview", body); code != 400 || out["error"] == "" {
			t.Errorf("%v: %d %v", body, code, out)
		}
	}
}

func TestRulesAtTheRelay(t *testing.T) {
	w := newWays(t, map[string][]string{"example.com": {goodCAA}})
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
	// The tunnel protocol takes no expiry this far off.
	doc.Rules = []ruleDoc{{ID: "r-far", When: whenDoc{Hosts: []string{"tlsapp.example.com"}}, ExpiresAt: new(time.Now().AddDate(200, 0, 0))}}
	w.mustPush(doc)
	testkit.Eventually(t, "the tunnel open without the refused filter", func() bool {
		resp, _, err := w.getVia(w.throughRelay(false, ""), "https://open.example.com/")
		return err == nil && resp.StatusCode == 200
	})
	if resp, _, err := w.getVia(w.throughRelay(false, ""), "https://tlsapp.example.com/"); err != nil || resp.StatusCode != 403 {
		t.Errorf("the frontend enforcing the refused filter's rule: %v %v", resp, err)
	}
	if resp, _ := w.get("https://tlsapp.example.com/lan"); resp.StatusCode != 200 {
		t.Errorf("a LAN visitor: %d", resp.StatusCode)
	}
}

func TestPlanRelayRespectsMaxMessageSize(t *testing.T) {
	// 64 valid rules each naming 30 long offered hosts would exceed 64 KiB if
	// planRelay checked only MaxFilters and MaxCIDRs.
	var names []string
	for i := range 30 {
		names = append(names, fmt.Sprintf("service-%02d-long-subdomain.example.com", i))
	}
	var rules []*rule
	for i := range 64 {
		w, err := compileWhen(whenDoc{Hosts: names})
		if err != nil {
			t.Fatal(err)
		}
		rules = append(rules, &rule{id: fmt.Sprintf("r-%02d", i), when: w})
	}
	now := time.Now()
	p := planRelay(rules, names, now)
	if len(p.filters) == 0 || len(p.filters) >= 64 {
		t.Fatalf("expected some filters kept home due to 64 KiB limit, got %d filters", len(p.filters))
	}
	var buf strings.Builder
	reg := tunnel.Registration{Revision: 1, Names: names, Filters: p.timed(now)}
	if err := tunnel.WriteMessage(&buf, reg); err != nil {
		t.Fatalf("planned registration exceeded WriteMessage limit: %v", err)
	}
}

func TestBans(t *testing.T) {
	h := newHarness(t)
	doc := h.webDoc(ruleDoc{ID: "r-1", When: whenDoc{Addresses: []string{"192.0.2.1"}}})
	h.mustPush(doc)
	fetch := func(client, path string) string {
		c, err := tls.Dial("tcp", h.visitors, &tls.Config{InsecureSkipVerify: true, ServerName: serverName})
		if err != nil {
			t.Fatal(err)
		}
		defer c.Close()
		c.SetDeadline(time.Now().Add(10 * time.Second))
		fmt.Fprintf(c, "GET %s HTTP/1.1\r\nHost: open.example.com\r\nCF-Connecting-IP: %s\r\nConnection: close\r\n\r\n", path, client)
		got, err := io.ReadAll(c)
		if errors.Is(err, os.ErrDeadlineExceeded) {
			t.Errorf("%s was left waiting", client)
		}
		return string(got)
	}
	fetch("203.0.113.7", "/before")

	now := time.Now()
	soon, later := now.Add(time.Minute), now.Add(2*time.Minute)
	doc.Bans = map[string]time.Time{"203.0.113.7/32": soon, "2001:db8:0:1::/64": later}
	h.mustPush(doc)
	for _, client := range []string{"203.0.113.7", "2001:db8:0:1::99"} {
		if got := fetch(client, "/during"); got != "" {
			t.Errorf("%s got %q", client, got)
		}
	}
	for _, client := range []string{"203.0.113.8", "2001:db8:0:2::99"} {
		if got := fetch(client, "/other"); !strings.HasPrefix(got, "HTTP/1.1 200") {
			t.Errorf("%s got %q", client, got)
		}
	}
	if h.recentFor("/before") == nil || h.recentFor("/during") != nil {
		t.Error("the requests before a ban should be kept, and those during it left out")
	}

	rt := h.f.routing.Load()
	for at, want := range map[time.Time]int{now: 2, soon: 1, later: 0} {
		f := planRelay(rt.forRelay(at), []string{"open.example.com"}, at).timed(at)
		if want == 0 {
			if len(f) != 1 || f[0].ID != "r-1" {
				t.Errorf("after the bans: %+v", f)
			}
			continue
		}
		if len(f) != 2 || len(f[0].CIDRs) != want || len(f[0].Names) != 0 || f[0].ExpiresIn != int64(later.Sub(at)/time.Second) {
			t.Errorf("want one filter first with %d bans, got %+v", want, f)
		}
	}
	v := &visit{via: "web", sni: serverName, origin: "internet", host: "open.example.com", req: &request{addr: netip.MustParseAddr("203.0.113.7")}}
	if rt.keeps(v, now) || !rt.keeps(v, soon) {
		t.Error("a banned address's open requests should end")
	}
	for i := range maxRelayBans + 5 {
		rt.bans[netip.PrefixFrom(netip.AddrFrom4([4]byte{198, 51, byte(i >> 8), byte(i)}), 32)] = soon
	}
	if f := planRelay(rt.forRelay(now), []string{"open.example.com"}, now).filters; len(f) != 2 || len(f[0].CIDRs) != maxRelayBans {
		t.Errorf("many bans should leave room for rules, got %d filters", len(f))
	}
	if code, _ := h.push(configDoc{Revision: doc.Revision, Domain: doc.Domain, AuthHost: doc.AuthHost, Bans: map[string]time.Time{"nope": soon}}); code != 400 {
		t.Errorf("a ban of no address: %d", code)
	}
}

func TestDeniedRequestsCountOnce(t *testing.T) {
	h := newHarness(t)
	doc := h.webDoc(ruleDoc{ID: "r-1", When: whenDoc{Path: "/blocked", PathIs: "prefix"}})
	doc.Hosts[0].Internet = true // and with it the sign-in host
	doc.Lockdowns = map[string]time.Time{"lanonly": time.Now().Add(time.Minute)}
	h.mustPush(doc)
	for _, c := range []struct{ what, host, path, want string }{
		{"an answer", "open.example.com", "/", "map[]"},
		{"a refusal", "gated.example.com", "/fa/401/x", "map[gated:1]"},
		{"a login path", "gated.example.com", "/fa/login/x", "map[gated:1]"},
		{"what a rule blocks", "open.example.com", "/blocked", "map[]"},
		{"an app locked down", "lanonly.example.com", "/fa/429/x", "map[]"},
		{"a host not served", "nope.example.com", "/", "map[]"},
	} {
		h.web("203.0.113.1", c.host, "GET", c.path, "")
		_, out := h.controlCall("POST", "/drain", map[string]string{"ack": ""})
		if got := fmt.Sprint(out["denied"]); got != c.want || fmt.Sprint(out["ban"]) != "[]" {
			t.Errorf("%s counted %s and banned %v, want %s", c.what, got, out["ban"], c.want)
		}
	}
	if resp, _ := h.get("https://nope.example.com/"); resp.StatusCode != 404 {
		t.Errorf("the LAN: %d", resp.StatusCode)
	}

	now := time.Now()
	var d denials
	deny := func(n int, client, bucket string) {
		for range n {
			d.add(&entry{Status: 401, routed: true, Via: "relay", bucket: bucket, req: &request{addr: netip.MustParseAddr(client)}}, now)
		}
	}
	expect := func(what, toward, ban string) {
		t.Helper()
		gotToward, gotBan := d.take()
		if fmt.Sprint(gotToward) != toward || fmt.Sprint(gotBan) != ban {
			t.Errorf("%s: %v and %v, want %s and %s", what, gotToward, gotBan, toward, ban)
		}
	}
	deny(15, "203.0.113.1", "a")
	deny(15, "203.0.113.1", "b")
	deny(5, "203.0.113.2", "a")
	expect("an address has one share", "map[a:20 b:5]", "[]")
	deny(banAt-11, "203.0.113.1", "a")
	expect("the rest is its own", "map[]", "[]")
	deny(1, "203.0.113.1", "a")
	expect("enough of those", "map[]", "[203.0.113.1/32]")
	deny(banAt/2, "2001:db8::1", "")
	deny(banAt/2, "2001:db8::2", "")
	expect("no app to count toward, from one /64", "map[]", "[2001:db8::/64]")
	deny(banAt-1, "203.0.113.3", "")
	now = now.Add(time.Minute)
	deny(1, "203.0.113.3", "")
	expect("slower than a ban", "map[]", "[]")
	now = now.Add(shareWindow)
	deny(1, "203.0.113.1", "a")
	expect("a new share", "map[a:1]", "[]")
	for range addrShare + banAt {
		d.add(&entry{Status: 401, routed: true, Via: "direct", bucket: "a", req: &request{addr: netip.MustParseAddr("10.0.0.5")}}, now)
	}
	expect("a proxy the gateway was not told of", "map[a:20]", "[]")
}

func TestRecentKeepsDeniedApart(t *testing.T) {
	var r ring
	for i := range 2*ringSize + 10 {
		e := &entry{Status: 200, routed: true}
		if i < 10 {
			e.Status = 401
		}
		r.add(e)
	}
	for _, c := range []struct {
		show        string
		after       uint64
		n           int
		first, last uint64
	}{
		{showAll, 0, ringSize, ringSize + 11, 2*ringSize + 10},
		{showAllowed, 0, ringSize, ringSize + 11, 2*ringSize + 10},
		{showDenied, 0, 10, 1, 10},
		{showDenied, 7, 3, 8, 10},
	} {
		got := r.since(c.after, c.show)
		if len(got) != c.n || got[0].ID != c.first || got[len(got)-1].ID != c.last {
			t.Errorf("%s after %d: %d requests, want %d from %d to %d", c.show, c.after, len(got), c.n, c.first, c.last)
		}
	}
	for status, want := range map[int]bool{200: false, 302: false, 401: true, 403: true, 404: false, 429: true, 502: false} {
		if e := (&entry{Status: status, routed: true}); e.denied() != want {
			t.Errorf("an app's %d: denied is %v", status, !want)
		}
	}
	if !(&entry{Status: 404}).denied() {
		t.Error("a host the gateway does not serve is denied")
	}

	h := newHarness(t)
	if code, _ := h.controlCall("GET", "/recent?show=some", nil); code != 400 {
		t.Errorf("an unknown filter: %d", code)
	}
}
