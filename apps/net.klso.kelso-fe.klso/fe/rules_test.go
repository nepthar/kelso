package main

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf8"
)

func strp(s string) *string { return &s }

func testView() reqView {
	return reqView{
		ip:     netip.MustParseAddr("203.0.113.9"),
		host:   "photos.example.com",
		method: "POST",
		path:   "/wp-login.php",
		query:  "a=1&b=2",
		hdr: http.Header{
			"User-Agent": {"python-requests/2.31"},
			"Accept":     {"text/html", "application/json"},
			"X-Empty":    {""},
		},
	}
}

func TestRulesPredicateMatch(t *testing.T) {
	cases := []struct {
		name string
		m    RuleMatch
		want bool
	}{
		{"ip eq bare", RuleMatch{Field: "ip", Op: "eq", Value: strp("203.0.113.9")}, true},
		{"ip eq cidr", RuleMatch{Field: "ip", Op: "eq", Value: strp("203.0.113.0/24")}, true},
		{"ip eq other", RuleMatch{Field: "ip", Op: "eq", Value: strp("198.51.100.7")}, false},
		{"ip in", RuleMatch{Field: "ip", Op: "in", Values: []string{"198.51.100.7", "203.0.0.0/8"}}, true},
		{"ip in v6 miss", RuleMatch{Field: "ip", Op: "in", Values: []string{"2001:db8::/32"}}, false},
		{"host eq case", RuleMatch{Field: "host", Op: "eq", Value: strp("Photos.Example.com")}, true},
		{"host prefix", RuleMatch{Field: "host", Op: "prefix", Value: strp("photos.")}, true},
		{"host contains", RuleMatch{Field: "host", Op: "contains", Value: strp("example")}, true},
		{"host in", RuleMatch{Field: "host", Op: "in", Values: []string{"X.example.com", "PHOTOS.example.com"}}, true},
		{"host regex", RuleMatch{Field: "host", Op: "regex", Value: strp(`^p[a-z]+\.`)}, true},
		{"host present", RuleMatch{Field: "host", Op: "present"}, true},
		{"host missing", RuleMatch{Field: "host", Op: "missing"}, false},
		{"method eq lower", RuleMatch{Field: "method", Op: "eq", Value: strp("post")}, true},
		{"method in", RuleMatch{Field: "method", Op: "in", Values: []string{"get", "head"}}, false},
		{"path prefix", RuleMatch{Field: "path", Op: "prefix", Value: strp("/wp-")}, true},
		{"path eq case-sensitive", RuleMatch{Field: "path", Op: "eq", Value: strp("/WP-login.php")}, false},
		{"path regex", RuleMatch{Field: "path", Op: "regex", Value: strp(`\.php$`)}, true},
		{"query contains", RuleMatch{Field: "query", Op: "contains", Value: strp("b=2")}, true},
		{"query eq", RuleMatch{Field: "query", Op: "eq", Value: strp("a=1&b=2")}, true},
		{"query missing", RuleMatch{Field: "query", Op: "missing"}, false},
		{"header contains", RuleMatch{Field: "header", Name: "user-agent", Op: "contains", Value: strp("python-requests")}, true},
		{"header joined", RuleMatch{Field: "header", Name: "Accept", Op: "eq", Value: strp("text/html, application/json")}, true},
		{"header present", RuleMatch{Field: "header", Name: "X-Empty", Op: "present"}, true},
		{"header missing", RuleMatch{Field: "header", Name: "Referer", Op: "missing"}, true},
		{"header absent eq", RuleMatch{Field: "header", Name: "Referer", Op: "eq", Value: strp("")}, true},
		{"header in", RuleMatch{Field: "header", Name: "User-Agent", Op: "in", Values: []string{"curl/8", "python-requests/2.31"}}, true},
		{"header regex", RuleMatch{Field: "header", Name: "User-Agent", Op: "regex", Value: strp(`^curl`)}, false},
		{"negate", RuleMatch{Field: "path", Op: "prefix", Value: strp("/wp-"), Negate: true}, false},
		{"negate miss", RuleMatch{Field: "ip", Op: "eq", Value: strp("10.0.0.1"), Negate: true}, true},
	}
	v := testView()
	for _, tc := range cases {
		p, err := compilePredicate(tc.m)
		if err != nil {
			t.Errorf("%s: compile: %v", tc.name, err)
			continue
		}
		if got := p.match(&v); got != tc.want {
			t.Errorf("%s: match = %v, want %v", tc.name, got, tc.want)
		}
	}
}

func TestRulesValidation(t *testing.T) {
	ok := RuleConfig{ID: "r-1", Mode: "enforce", Action: "drop", When: []RuleMatch{{Field: "path", Op: "eq", Value: strp("/")}}}
	cases := []struct {
		name string
		edit func(*RuleConfig)
		want string
	}{
		{"bad id", func(r *RuleConfig) { r.ID = "a b" }, "must be 1-64 characters"},
		{"empty id", func(r *RuleConfig) { r.ID = "" }, "must be 1-64 characters"},
		{"long id", func(r *RuleConfig) { r.ID = strings.Repeat("a", 65) }, "must be 1-64 characters"},
		{"long note", func(r *RuleConfig) { r.Note = strings.Repeat("x", 201) }, "note is longer than 200"},
		{"mode", func(r *RuleConfig) { r.Mode = "shadow" }, `mode "shadow"`},
		{"action", func(r *RuleConfig) { r.Action = "tarpit" }, `action "tarpit"`},
		{"no when", func(r *RuleConfig) { r.When = nil }, "at least one condition"},
		{"field", func(r *RuleConfig) { r.When[0].Field = "cookie" }, `field "cookie"`},
		{"op", func(r *RuleConfig) { r.When[0].Op = "glob" }, `op "glob"`},
		{"header no name", func(r *RuleConfig) { r.When[0].Field = "header" }, "header needs a name"},
		{"name on path", func(r *RuleConfig) { r.When[0].Name = "X" }, "name is only for header"},
		{"present with value", func(r *RuleConfig) { r.When[0].Op = "present" }, "present takes no value"},
		{"in with value", func(r *RuleConfig) { r.When[0].Op = "in" }, "in takes values"},
		{"in empty", func(r *RuleConfig) { r.When[0] = RuleMatch{Field: "path", Op: "in", Values: []string{}} }, "non-empty values"},
		{"eq no value", func(r *RuleConfig) { r.When[0].Value = nil }, "eq needs a value"},
		{"eq with values", func(r *RuleConfig) { r.When[0].Values = []string{"a"} }, "eq takes value, not values"},
		{"bad regex", func(r *RuleConfig) { r.When[0] = RuleMatch{Field: "path", Op: "regex", Value: strp("(")} }, "regex"},
		{"ip prefix", func(r *RuleConfig) { r.When[0] = RuleMatch{Field: "ip", Op: "prefix", Value: strp("10.")} }, "ip accepts only eq and in"},
		{"ip bad", func(r *RuleConfig) { r.When[0] = RuleMatch{Field: "ip", Op: "in", Values: []string{"nope"}} }, `"nope" is not an IP or CIDR`},
	}
	for _, tc := range cases {
		rc := ok
		rc.When = append([]RuleMatch(nil), ok.When...)
		tc.edit(&rc)
		_, err := compileRules([]RuleConfig{rc}, nil)
		if err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: err = %v, want containing %q", tc.name, err, tc.want)
		}
	}
	if _, err := compileRules([]RuleConfig{ok, ok}, nil); err == nil || !strings.Contains(err.Error(), "used twice") {
		t.Errorf("duplicate id: err = %v", err)
	}
	if _, err := compileRules([]RuleConfig{ok}, nil); err != nil {
		t.Errorf("valid rule: %v", err)
	}
}

func TestRulesEvaluate(t *testing.T) {
	past := time.Now().Add(-time.Minute)
	future := time.Now().Add(time.Hour)
	path := []RuleMatch{{Field: "path", Op: "prefix", Value: strp("/wp-")}}
	set, err := compileRules([]RuleConfig{
		{ID: "expired", Mode: "enforce", Action: "drop", ExpiresAt: &past, When: path},
		{ID: "nomatch", Mode: "enforce", Action: "drop", When: []RuleMatch{{Field: "method", Op: "eq", Value: strp("GET")}}},
		{ID: "shadow1", Mode: "log_only", Action: "close", When: path},
		{ID: "shadow2", Mode: "log_only", Action: "drop", When: path},
		{ID: "live", Mode: "enforce", Action: "auth", ExpiresAt: &future, When: path},
		{ID: "after", Mode: "enforce", Action: "drop", When: path},
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	v := testView()
	decide, shadow := set.evaluate(&v, time.Now())
	if decide == nil || decide.id != "live" || shadow == nil || shadow.id != "shadow1" {
		t.Fatalf("decide=%v shadow=%v", decide, shadow)
	}
	hits := map[string]int64{}
	for _, s := range set.stats(time.Now()) {
		hits[s.ID] = s.Hits
	}
	want := map[string]int64{"expired": 0, "nomatch": 0, "shadow1": 1, "shadow2": 1, "live": 1, "after": 0}
	for id, n := range want {
		if hits[id] != n {
			t.Errorf("hits[%s] = %d, want %d", id, hits[id], n)
		}
	}
	if st := set.stats(time.Now()); !st[0].Expired || st[4].Expired {
		t.Errorf("expired flags wrong: %+v", st)
	}
}

func TestRecentRing(t *testing.T) {
	var r recentRing
	if got := r.since(0); len(got) != 0 {
		t.Fatalf("empty ring returned %d", len(got))
	}
	v := testView()
	for range 1005 {
		r.add(newRecentEntry(&v, time.Now(), 200, 0, nil, nil))
	}
	all := r.since(0)
	if len(all) != recentSize || all[0].seq != 6 || all[len(all)-1].seq != 1005 {
		t.Fatalf("len=%d first=%d last=%d", len(all), all[0].seq, all[len(all)-1].seq)
	}
	tail := r.since(1002)
	if len(tail) != 3 || tail[0].seq != 1003 {
		t.Fatalf("since(1002) = %d entries starting %d", len(tail), tail[0].seq)
	}
	if got := r.since(1005); len(got) != 0 {
		t.Fatalf("since(last) returned %d", len(got))
	}

	long := testView()
	long.path = "/" + strings.Repeat("p", 600)
	long.host = strings.Repeat("h", 200)
	e := newRecentEntry(&long, time.Now(), 200, 0, nil, nil)
	if len(e.path) != 512 || len(e.host) != 128 {
		t.Fatalf("truncation: path=%d host=%d", len(e.path), len(e.host))
	}

	// Truncation must not split multi-byte UTF-8 runes.
	utf8Path := strings.Repeat("a", 510) + "éé"
	if got := truncate(utf8Path, 511); !utf8.ValidString(got) || len(got) != 510 {
		t.Fatalf("utf8 truncate: valid=%v len=%d got=%q", utf8.ValidString(got), len(got), got)
	}
}

// startRulesGateway runs a gateway with a direct listener and a control socket.
func startRulesGateway(t *testing.T, cfg GatewayConfig) (gw *Gateway, ctl *http.Client, pki *testPKI) {
	t.Helper()
	pki = newTestPKI(t)
	certPath, keyPath, _ := pki.issueServerOnlyCert(t, t.TempDir(), "app.example.test", "nope.example.test")
	cp, err := NewStaticCertProvider(certPath, keyPath)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { cp.Close() })
	sockDir, err := os.MkdirTemp("", "kelso-fe-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(sockDir) })
	sock := filepath.Join(sockDir, "c.sock")

	cfg.ListenAddr = "127.0.0.1:0"
	cfg.ControlSocket = sock
	cfg.CertProvider = cp
	cfg.Logger = testLog(t)
	gw, err = NewGateway(cfg)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { _ = gw.Run(ctx); close(done) }()
	t.Cleanup(func() { cancel(); <-done })
	return gw, newUnixHTTPClient(sock), pki
}

func controlJSON(t *testing.T, client *http.Client, method, path, body string, out any) int {
	t.Helper()
	req, err := http.NewRequest(method, "http://unix"+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("%s %s: %v", method, path, err)
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(resp.Body)
	if out != nil && resp.StatusCode == http.StatusOK {
		if err := json.Unmarshal(data, out); err != nil {
			t.Fatalf("%s %s: decode %q: %v", method, path, data, err)
		}
	}
	if resp.StatusCode != http.StatusOK && out != nil {
		if e, ok := out.(*map[string]any); ok {
			_ = json.Unmarshal(data, e)
		}
	}
	return resp.StatusCode
}

type recentResp struct {
	Entries   []recentJSON `json:"entries"`
	StartedAt string       `json:"started_at"`
	Reset     bool         `json:"reset"`
}

type rulesTestResp struct {
	Tested  int            `json:"tested"`
	Matched int            `json:"matched"`
	Seqs    []uint64       `json:"seqs"`
	IPs     map[string]int `json:"ips"`
}

func TestRulesControlAPI(t *testing.T) {
	gw, ctl, _ := startRulesGateway(t, GatewayConfig{Dev: true})
	v := testView()
	gw.recent.add(newRecentEntry(&v, time.Now(), 200, 0, nil, nil))

	good := `{"rules":[{"id":"r1","mode":"enforce","action":"drop","when":[{"field":"path","op":"prefix","value":"/wp-"}]}]}`
	var put map[string]any
	if code := controlJSON(t, ctl, "PUT", "/v1/conf_rules", good, &put); code != 200 || put["rules"] != float64(1) {
		t.Fatalf("PUT good: %d %v", code, put)
	}
	inject := `{"requests":[
		{"ip":"203.0.113.9","host":"Photos.Example.com:443","method":"post","path":"/wp-login.php","headers":{"user-agent":"python-requests/2.31"},"status":200,"duration_ms":12.5},
		{"ip":"203.0.113.10","host":"photos.example.com","method":"GET","path":"/","status":200,"duration_ms":1}]}`
	var inj map[string]any
	if code := controlJSON(t, ctl, "POST", "/v1/dev_inject", inject, &inj); code != 200 || inj["injected"] != float64(2) {
		t.Fatalf("inject: %d %v", code, inj)
	}

	for _, bad := range []string{
		`{"rules":[{"id":"r1","mode":"enforce","action":"drop","when":[]}]}`,
		`{"rules":[{"id":"r1","mode":"enforce","action":"drop","when":[{"field":"path","op":"eq","value":"/"}],"extra":1}]}`,
		`{}`,
		`not json`,
	} {
		var e map[string]any
		if code := controlJSON(t, ctl, "PUT", "/v1/conf_rules", bad, &e); code != 400 || e["error"] == nil {
			t.Fatalf("bad PUT %s: %d %v", bad, code, e)
		}
	}

	var stats gatewayStatsSnapshot
	controlJSON(t, ctl, "GET", "/v1/stats", "", &stats)
	if len(stats.Rules) != 1 || stats.Rules[0].ID != "r1" || stats.Rules[0].Hits != 1 || stats.StartedAt == "" {
		t.Fatalf("stats after bad PUT: %+v", stats)
	}

	// Counters carry over by id; a new id starts at zero.
	two := `{"rules":[
		{"id":"r0","mode":"log_only","action":"close","when":[{"field":"method","op":"eq","value":"POST"}]},
		{"id":"r1","mode":"enforce","action":"drop","when":[{"field":"path","op":"prefix","value":"/wp-"}]}]}`
	controlJSON(t, ctl, "PUT", "/v1/conf_rules", two, nil)
	controlJSON(t, ctl, "GET", "/v1/stats", "", &stats)
	if len(stats.Rules) != 2 || stats.Rules[0].Hits != 0 || stats.Rules[1].Hits != 1 {
		t.Fatalf("carry-over: %+v", stats.Rules)
	}

	var rec recentResp
	controlJSON(t, ctl, "GET", "/v1/recent", "", &rec)
	if len(rec.Entries) != 3 {
		t.Fatalf("recent: %d entries", len(rec.Entries))
	}
	e := rec.Entries[1]
	if e.Seq != 2 || e.IP != "203.0.113.9" || e.Host != "photos.example.com" || e.Method != "POST" ||
		e.Status != 403 || e.DurationMS != 12.5 || e.UserAgent != "python-requests/2.31" ||
		e.RuleID != "r1" || e.RuleAction != "drop" || e.RuleMode != "enforce" || !strings.HasSuffix(e.Time, "Z") {
		t.Fatalf("injected entry: %+v", e)
	}
	if rec.Entries[2].Status != 200 || rec.Entries[2].RuleID != "" {
		t.Fatalf("unmatched entry: %+v", rec.Entries[2])
	}
	controlJSON(t, ctl, "GET", "/v1/recent?after=2", "", &rec)
	if len(rec.Entries) != 1 || rec.Entries[0].Seq != 3 {
		t.Fatalf("after=2: %+v", rec.Entries)
	}
	if code := controlJSON(t, ctl, "GET", "/v1/recent?after=x", "", nil); code != 400 {
		t.Fatalf("after=x: %d", code)
	}

	var rt rulesTestResp
	code := controlJSON(t, ctl, "POST", "/v1/rules_test",
		`{"rule":{"id":"t","mode":"enforce","action":"drop","when":[{"field":"header","name":"User-Agent","op":"contains","value":"python"}]}}`, &rt)
	if code != 200 || rt.Tested != 3 || rt.Matched != 2 || len(rt.Seqs) != 2 || rt.Seqs[0] != 2 || rt.Seqs[1] != 1 || rt.IPs["203.0.113.9"] != 2 {
		t.Fatalf("rules_test: %d %+v", code, rt)
	}
	var e2 map[string]any
	code = controlJSON(t, ctl, "POST", "/v1/rules_test",
		`{"rule":{"id":"t","mode":"enforce","action":"drop","when":[{"field":"header","name":"Cookie","op":"present"}]}}`, &e2)
	if code != 400 || !strings.Contains(fmt.Sprint(e2["error"]), "is not recorded, so it cannot be tested") {
		t.Fatalf("rules_test unrecorded header: %d %v", code, e2)
	}
}

func TestRulesDevInjectNeedsDev(t *testing.T) {
	_, ctl, _ := startRulesGateway(t, GatewayConfig{})
	if code := controlJSON(t, ctl, "POST", "/v1/dev_inject", `{"requests":[]}`, nil); code != http.StatusNotFound && code != http.StatusMethodNotAllowed {
		t.Fatalf("dev_inject without -dev: %d", code)
	}
}

func TestRecentConcurrentWithDryRun(t *testing.T) {
	gw, ctl, _ := startRulesGateway(t, GatewayConfig{})
	stop := make(chan struct{})
	var wg sync.WaitGroup
	for range 4 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			v := testView()
			for {
				select {
				case <-stop:
					return
				default:
					gw.recent.add(newRecentEntry(&v, time.Now(), 200, 0, nil, nil))
				}
			}
		}()
	}
	waiterDone := make(chan struct{})
	go func() {
		defer close(waiterDone)
		for {
			select {
			case <-stop:
				return
			default:
			}
			last := gw.recent.since(0)
			gw.recent.wait(context.Background(), last[len(last)-1].seq, 50*time.Millisecond)
		}
	}()
	for range 20 {
		var rt rulesTestResp
		if code := controlJSON(t, ctl, "POST", "/v1/rules_test",
			`{"rule":{"id":"t","mode":"enforce","action":"drop","when":[{"field":"path","op":"regex","value":"^/(wp|xmlrpc).*\\.php$"}]}}`, &rt); code != 200 {
			t.Fatalf("rules_test: %d", code)
		}
		var rec recentResp
		controlJSON(t, ctl, "GET", "/v1/recent", "", &rec)
	}
	close(stop)
	wg.Wait()
	<-waiterDone
}

func h1Client(addr string, pki *testPKI) *http.Client {
	return &http.Client{Transport: &http.Transport{
		TLSClientConfig: &tls.Config{RootCAs: pki.rootPool, NextProtos: []string{"http/1.1"}},
		TLSNextProto:    map[string]func(string, *tls.Conn) http.RoundTripper{},
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "tcp", addr)
		},
	}}
}

func TestRulesEndToEnd(t *testing.T) {
	var authCalls atomic.Int64
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusTeapot)
		fmt.Fprint(w, "backend")
	}))
	defer backend.Close()
	authSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		authCalls.Add(1)
		http.Error(w, "sign in", http.StatusUnauthorized)
	}))
	defer authSrv.Close()

	gw, ctl, pki := startRulesGateway(t, GatewayConfig{
		Routes:      []RouteConfig{{Host: "app.example.test", Upstream: backend.URL}},
		ForwardAuth: authSrv.URL,
	})
	h2 := newRelayClient(t, gw.ListenAddr(), pki)
	h1 := h1Client(gw.ListenAddr(), pki)

	rules := `{"rules":[
		{"id":"shadow","mode":"log_only","action":"drop","when":[{"field":"path","op":"prefix","value":"/"}]},
		{"id":"drop","mode":"enforce","action":"drop","when":[{"field":"path","op":"eq","value":"/drop"}]},
		{"id":"close","mode":"enforce","action":"close","when":[{"field":"path","op":"eq","value":"/close"}]},
		{"id":"auth","mode":"enforce","action":"auth","when":[{"field":"path","op":"eq","value":"/auth"}]}]}`
	if code := controlJSON(t, ctl, "PUT", "/v1/conf_rules", rules, nil); code != 200 {
		t.Fatalf("PUT rules: %d", code)
	}

	get := func(c *http.Client, path string, hdr map[string]string) (int, error) {
		req, _ := http.NewRequest("GET", "https://app.example.test"+path+"?q=1", nil)
		for k, v := range hdr {
			req.Header.Set(k, v)
		}
		resp, err := c.Do(req)
		if err != nil {
			return 0, err
		}
		_, _ = io.Copy(io.Discard, resp.Body)
		_ = resp.Body.Close()
		return resp.StatusCode, nil
	}
	mustStatus := func(c *http.Client, path string, want int) {
		t.Helper()
		code, err := get(c, path, map[string]string{"User-Agent": "ua-test", "Referer": "https://ref/"})
		if err != nil || code != want {
			t.Fatalf("GET %s: %d %v, want %d", path, code, err, want)
		}
	}

	mustStatus(h2, "/ok", http.StatusTeapot) // log_only does not block
	mustStatus(h2, "/drop", http.StatusForbidden)
	mustStatus(h2, "/auth", http.StatusUnauthorized)
	if authCalls.Load() != 1 {
		t.Fatalf("auth calls = %d", authCalls.Load())
	}
	for name, c := range map[string]*http.Client{"h1": h1, "h2": h2} {
		if _, err := get(c, "/close", nil); err == nil {
			t.Fatalf("%s: close rule returned a response", name)
		}
		mustStatus(c, "/ok", http.StatusTeapot)
	}

	// Unrouted host: rules still run (so scanners hitting bogus Host headers can
	// be dropped/closed), while unmatched paths still return 404.
	nope := &http.Client{Transport: &http.Transport{
		TLSClientConfig: &tls.Config{RootCAs: pki.rootPool, ServerName: "nope.example.test"},
	}}
	nopeDropReq, _ := http.NewRequest("GET", "https://"+gw.ListenAddr()+"/drop", nil)
	nopeDropReq.Host = "nope.example.test"
	resp, err := nope.Do(nopeDropReq)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("unrouted /drop: %d, want 403", resp.StatusCode)
	}
	nopeMissReq, _ := http.NewRequest("GET", "https://"+gw.ListenAddr()+"/miss", nil)
	nopeMissReq.Host = "nope.example.test"
	resp, err = nope.Do(nopeMissReq)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("unrouted /miss: %d, want 404", resp.StatusCode)
	}

	var rec recentResp
	controlJSON(t, ctl, "GET", "/v1/recent", "", &rec)
	type row struct {
		path, rule, mode string
		status           int
	}
	var got []row
	for _, e := range rec.Entries {
		got = append(got, row{e.Path, e.RuleID, e.RuleMode, e.Status})
	}
	want := []row{
		{"/ok", "shadow", "log_only", 418},
		{"/drop", "drop", "enforce", 403},
		{"/auth", "auth", "enforce", 401},
	}
	for i, w := range want {
		if got[i] != w {
			t.Fatalf("entry %d = %+v, want %+v (all %+v)", i, got[i], w, got)
		}
	}
	var closes int
	for _, e := range rec.Entries {
		if e.Path == "/close" {
			closes++
			if e.Status != 0 || e.RuleAction != "close" {
				t.Fatalf("close entry: %+v", e)
			}
		}
	}
	if closes < 2 {
		t.Fatalf("close entries = %d, want >= 2 (%+v)", closes, got)
	}
	last := rec.Entries[len(rec.Entries)-1]
	prev := rec.Entries[len(rec.Entries)-2]
	if prev.Host != "nope.example.test" || prev.Status != 403 || prev.RuleID != "drop" {
		t.Fatalf("unrouted /drop entry: %+v", prev)
	}
	if last.Host != "nope.example.test" || last.Status != 404 || last.RuleID != "shadow" {
		t.Fatalf("unrouted /miss entry: %+v", last)
	}
	first := rec.Entries[0]
	if first.IP != "127.0.0.1" || first.Host != "app.example.test" || first.Method != "GET" || first.Query != "q=1" ||
		first.UserAgent != "ua-test" || first.Referer != "https://ref/" || first.RuleAction != "drop" || first.DurationMS <= 0 {
		t.Fatalf("first entry: %+v", first)
	}

	var stats gatewayStatsSnapshot
	controlJSON(t, ctl, "GET", "/v1/stats", "", &stats)
	if stats.Rules[0].Hits < 8 || stats.Rules[1].Hits != 2 || stats.Rules[3].Hits != 1 {
		t.Fatalf("hits: %+v", stats.Rules)
	}

	// An allowlisted peer bypasses enforce rules.
	if code := controlJSON(t, ctl, "PUT", "/v1/conf_allowlist", `{"cidrs":["127.0.0.1"]}`, nil); code != 200 {
		t.Fatalf("allowlist: %d", code)
	}
	mustStatus(h2, "/drop", http.StatusTeapot)
}

func recordOne(gw *Gateway) {
	v := testView()
	gw.recent.add(newRecentEntry(&v, time.Now(), 200, 0, nil, nil))
}

func getRecent(ctx context.Context, ctl *http.Client, query string) (recentResp, int, error) {
	var rec recentResp
	req, _ := http.NewRequestWithContext(ctx, "GET", "http://unix/v1/recent?"+query, nil)
	resp, err := ctl.Do(req)
	if err != nil {
		return rec, 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == 200 {
		err = json.NewDecoder(resp.Body).Decode(&rec)
	}
	return rec, resp.StatusCode, err
}

func waiterCount(gw *Gateway) int {
	gw.recent.mu.Lock()
	defer gw.recent.mu.Unlock()
	return gw.recent.waiters
}

func waitForWaiters(t *testing.T, gw *Gateway, n int) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for waiterCount(gw) != n {
		if time.Now().After(deadline) {
			t.Fatalf("waiters = %d, want %d", waiterCount(gw), n)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func TestRecentLongPoll(t *testing.T) {
	gw, ctl, _ := startRulesGateway(t, GatewayConfig{})
	ctx := context.Background()
	recordOne(gw)

	t.Run("immediate", func(t *testing.T) {
		start := time.Now()
		rec, code, err := getRecent(ctx, ctl, "after=0&wait=3s")
		if err != nil || code != 200 || len(rec.Entries) != 1 || time.Since(start) > time.Second {
			t.Fatalf("code=%d err=%v entries=%d took=%s", code, err, len(rec.Entries), time.Since(start))
		}
	})

	t.Run("timeout", func(t *testing.T) {
		start := time.Now()
		rec, code, err := getRecent(ctx, ctl, "after=1&wait=100ms")
		if err != nil || code != 200 || rec.Entries == nil || len(rec.Entries) != 0 || time.Since(start) < 100*time.Millisecond {
			t.Fatalf("code=%d err=%v entries=%v took=%s", code, err, rec.Entries, time.Since(start))
		}
		waitForWaiters(t, gw, 0)
	})

	t.Run("two waiters wake", func(t *testing.T) {
		type result struct {
			rec  recentResp
			err  error
			took time.Duration
		}
		results := make(chan result, 2)
		for range 2 {
			go func() {
				start := time.Now()
				rec, _, err := getRecent(ctx, ctl, "after=1&wait=4s")
				results <- result{rec, err, time.Since(start)}
			}()
		}
		waitForWaiters(t, gw, 2)
		recordOne(gw)
		for range 2 {
			r := <-results
			if r.err != nil || len(r.rec.Entries) != 1 || r.rec.Entries[0].Seq != 2 || r.took > 2*time.Second {
				t.Fatalf("waiter: err=%v entries=%+v took=%s", r.err, r.rec.Entries, r.took)
			}
		}
		waitForWaiters(t, gw, 0)
	})

	t.Run("ahead of last keeps waiting", func(t *testing.T) {
		done := make(chan recentResp, 1)
		go func() {
			rec, _, _ := getRecent(ctx, ctl, "after=3&wait=4s")
			done <- rec
		}()
		waitForWaiters(t, gw, 1)
		recordOne(gw) // seq 3, not newer than after
		select {
		case rec := <-done:
			t.Fatalf("returned early with %+v", rec.Entries)
		case <-time.After(100 * time.Millisecond):
		}
		recordOne(gw) // seq 4
		if rec := <-done; len(rec.Entries) != 1 || rec.Entries[0].Seq != 4 {
			t.Fatalf("entries = %+v", rec.Entries)
		}
		waitForWaiters(t, gw, 0)
	})

	t.Run("client cancels", func(t *testing.T) {
		cctx, cancel := context.WithCancel(ctx)
		done := make(chan error, 1)
		go func() {
			_, _, err := getRecent(cctx, ctl, "after=4&wait=4s")
			done <- err
		}()
		waitForWaiters(t, gw, 1)
		cancel()
		if err := <-done; err == nil {
			t.Fatal("cancelled request returned no error")
		}
		waitForWaiters(t, gw, 0)
		gw.recent.mu.Lock()
		wake := gw.recent.wake
		gw.recent.mu.Unlock()
		if wake != nil {
			t.Fatal("wake channel left behind")
		}
	})

	t.Run("started mismatch resets immediately", func(t *testing.T) {
		start := time.Now()
		rec, code, err := getRecent(ctx, ctl, "after=999&wait=4s&started=2000-01-01T00:00:00.000Z")
		if err != nil || code != 200 || !rec.Reset || rec.StartedAt == "" || len(rec.Entries) == 0 || time.Since(start) > time.Second {
			t.Fatalf("code=%d err=%v reset=%v started=%q entries=%d took=%s", code, err, rec.Reset, rec.StartedAt, len(rec.Entries), time.Since(start))
		}
		same, code, err := getRecent(ctx, ctl, "after=4&wait=50ms&started="+rec.StartedAt)
		if err != nil || code != 200 || same.Reset || same.StartedAt != rec.StartedAt {
			t.Fatalf("same started: code=%d err=%v reset=%v started=%q", code, err, same.Reset, same.StartedAt)
		}
	})

	t.Run("bad wait", func(t *testing.T) {
		for _, q := range []string{"wait=1s", "after=0&wait=31s", "after=0&wait=-1s", "after=0&wait=soon"} {
			if _, code, _ := getRecent(ctx, ctl, q); code != 400 {
				t.Errorf("%s: %d, want 400", q, code)
			}
		}
	})
}
