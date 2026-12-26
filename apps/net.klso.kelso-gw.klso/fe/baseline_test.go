package main

import (
	"bytes"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

// baselineCase is one case of testdata/traefik_baseline.json.
type baselineCase struct {
	Name    string `json:"name"`
	Request struct {
		Entrypoint string  `json:"entrypoint"`
		Raw        string  `json:"raw"`
		SNI        *string `json:"sni"`
		Curl       string  `json:"curl"`
	} `json:"request"`
	Response *struct {
		StatusLine     string   `json:"status_line"`
		Headers        []string `json:"headers"`
		Body           *string  `json:"body"`
		BodyRawChunked *string  `json:"body_raw_chunked"`
	} `json:"response"`
	TLS *struct {
		CertSubject string  `json:"cert_subject"`
		ALPN        *string `json:"alpn"`
	} `json:"tls"`
	Exchange []string `json:"exchange"`
	Echo     []rec    `json:"echo"`
	EchoTLS  []rec    `json:"echo-tls"`
	Main     []rec    `json:"main"`
	Admin    []rec    `json:"admin"`
	Auth     []rec    `json:"auth"`
}

// Cases where the frontend means to differ from Traefik, and why. Every
// other case is replayed. Differences common to every case are in
// expectHeaders.
var differs = map[string]string{
	"websecure-plain-http":           "plain HTTP on a TLS port gets Go's 400 with a hint, not a 404 as if it had been routed",
	"admin-entrypoint-plain-http":    "plain HTTP on a TLS port gets Go's 400 with a hint, not a 404 as if it had been routed",
	"auth-unresolvable":              "no answer from /forward-auth is a 502, not an empty 500 (TestAuthUnreachable)",
	"paused-get":                     "a paused host is refused here, not by the controller (TestPausedIsRefusedHere)",
	"paused-post":                    "a paused host is refused here, not by the controller (TestPausedIsRefusedHere)",
	"auth-big":                       "a 2xx answer's body is ignored, so a large one lets the request through instead of becoming an empty 401",
	"auth-big-denied":                "a refusal's body reaches the visitor up to 64 KiB instead of becoming empty (TestAuthDenials)",
	"redirect-gated.example.com.":    "a name with a trailing dot is under the domain, so port 80 redirects it as 443 serves it",
	"redirect-odd-path":              "the redirect keeps the path as sent, after the host, instead of cleaning it to /",
	"kelso-prefix-/%2ekelso/x":       "paths are not cleaned: only a literal /.kelso/ prefix goes to the controller, so this reaches the app behind /forward-auth",
	"kelso-prefix-//.kelso/x":        "paths are not cleaned: only a literal /.kelso/ prefix goes to the controller, so this reaches the app behind /forward-auth",
	"kelso-prefix-/x/../.kelso/x":    "paths are not cleaned: only a literal /.kelso/ prefix goes to the controller, so this reaches the app behind /forward-auth",
	"path-gated-/a#frag":             "a target is passed on as sent, # included, where Traefik refused it (TestQueryAndPathByteForByte)",
	"path-open-/a#frag":              "a target is passed on as sent, # included, where Traefik refused it (TestQueryAndPathByteForByte)",
	"kelso-prefix-/.kelso/../secret": "paths are not cleaned: the literal /.kelso/ prefix goes to the controller, and the app never sees it",
	// Direct requests carrying CF-Connecting-IP without a matching web gateway
	// connector are refused with 403 so a misconfigured or removed Cloudflare
	// Tunnel fails closed instead of losing visitor addresses (TestWebConnector).
	"spoof-plain-open":                             "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-plain-gated":                            "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-plain-gated-identity":                   "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-plain-lanonly":                          "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-underscores-open":                       "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-underscores-gated":                      "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-underscores-gated-identity":             "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-underscores-lanonly":                    "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-mixed-case-open":                        "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-mixed-case-gated":                       "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-mixed-case-gated-identity":              "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-mixed-case-lanonly":                     "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-duplicates-open":                        "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-duplicates-gated":                       "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-duplicates-gated-identity":              "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-duplicates-lanonly":                     "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-named-in-connection-open":               "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-named-in-connection-gated":              "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-named-in-connection-gated-identity":     "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"spoof-named-in-connection-lanonly":            "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
	"h2-spoof":                                     "direct request carrying CF-Connecting-IP without a matching web gateway is refused (TestWebConnector)",
}

func TestTraefikBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/traefik_baseline.json")
	if err != nil {
		t.Fatal(err)
	}
	var baseline struct {
		Cases []baselineCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &baseline); err != nil {
		t.Fatal(err)
	}
	h := newHarness(t)
	doc := h.baseline()
	for i := range doc.Hosts {
		doc.Hosts[i].Internet = true
	}
	h.mustPush(doc)
	replayed := 0
	for _, c := range baseline.Cases {
		if _, ok := differs[c.Name]; ok {
			continue
		}
		replayed++
		h.replay(t, &c)
	}
	if replayed+len(differs) != len(baseline.Cases) {
		t.Errorf("a case in differs is not in the baseline")
	}
}

func (h *harness) replay(t *testing.T, c *baselineCase) {
	fail := func(format string, args ...any) {
		t.Helper()
		t.Errorf("%s: %s", c.Name, fmt.Sprintf(format, args...))
	}
	var resp *http.Response
	var body []byte
	var client []string
	var target string
	switch {
	case c.Request.Curl != "":
		resp, body, client, target = h.replayH2(t, c)
	case c.Request.Raw == "":
		conn, err := tls.Dial("tcp", h.visitors, &tls.Config{InsecureSkipVerify: true, NextProtos: []string{"h2", "http/1.1"}})
		if err != nil {
			fail("%v", err)
			return
		}
		defer conn.Close()
		if got := conn.ConnectionState().NegotiatedProtocol; got != *c.TLS.ALPN {
			fail("ALPN %q, want %q", got, *c.TLS.ALPN)
		}
		return
	default:
		lines := strings.Split(strings.SplitN(c.Request.Raw, "\r\n\r\n", 2)[0], "\r\n")
		client, target = lines[1:], strings.Fields(lines[0])[1]
		listener := map[string]string{"websecure": "visitors", "admin": "admin", "web": "redirect"}[c.Request.Entrypoint]
		var state tls.ConnectionState
		var conn net.Conn
		send := c.Request.Raw
		if strings.HasSuffix(send, "\r\n\r\n") && strings.EqualFold(headerValue(client, "Transfer-Encoding"), "chunked") {
			send += c.Echo[0].Body // the chunks the probe sent are kept only as the app got them
		}
		resp, state, conn, _ = h.exchange(listener, c.Request.SNI, send)
		if c.TLS != nil && "subject=CN="+state.PeerCertificates[0].Subject.CommonName != c.TLS.CertSubject {
			fail("certificate %s", state.PeerCertificates[0].Subject)
		}
		if resp.StatusCode == http.StatusSwitchingProtocols {
			io.WriteString(conn, "frame")
			got := make([]byte, 5)
			if _, err := io.ReadFull(conn, got); err != nil || string(got) != "frame" {
				fail("websocket echoed %q, %v", got, err)
			}
			conn.Close()
		} else {
			body, _ = io.ReadAll(resp.Body)
		}
	}
	h.compareResponse(fail, c, resp, body)

	take := map[string]bool{}
	if strings.HasPrefix(strings.ToLower(headerValue(client, "Host")), "gated.") {
		take = map[string]bool{"remote-user": true, "remote-email": true}
	}
	time.Sleep(10 * time.Millisecond) // the websocket's app request is recorded as it closes
	got := map[string][]rec{"echo": append(h.echo.take(), h.echoTLS.take()...), "admin": h.adminSrv.take()}
	for _, r := range h.main.take() {
		got[r.Server] = append(got[r.Server], r)
	}
	// Traefik skipped authorization on open routes. The gateway asks even
	// when the app will fail to answer. Check that extra call separately.
	if len(c.Auth) == 0 && (len(c.Echo)+len(c.EchoTLS) > 0 || c.Name == "upstream-refused" || c.Name == "upstream-bad-cert") {
		auth := got["auth"]
		if len(auth) != 1 || auth[0].RequestLine != "GET /forward-auth HTTP/1.1" || headerValue(auth[0].Headers, "X-Forwarded-Host") == "" {
			fail("expected one hostname authorization, got %v", auth)
		}
		delete(got, "auth")
	}
	for server, want := range map[string][]rec{"echo": append(c.Echo, c.EchoTLS...), "main": c.Main, "admin": c.Admin, "auth": c.Auth} {
		if len(got[server]) != len(want) {
			fail("%s got %d requests, want %d: %v", server, len(got[server]), len(want), got[server])
			continue
		}
		for i, w := range want {
			g := got[server][i]
			if line := expectLine(c, server, w.RequestLine, target); g.RequestLine != line {
				fail("%s got %q, want %q", server, g.RequestLine, line)
			}
			wantHeaders := expectHeaders(c, server, client, take, target, w.Headers)
			if gotHeaders := normalize(g.Headers); !slices.Equal(gotHeaders, wantHeaders) {
				fail("%s headers\n got: %q\nwant: %q", server, gotHeaders, wantHeaders)
			}
			wantBody := w.Body
			if strings.EqualFold(headerValue(w.Headers, "Transfer-Encoding"), "chunked") {
				wantBody = dechunk(wantBody)
			}
			if g.Body != wantBody {
				fail("%s body %q, want %q", server, g.Body, wantBody)
			}
		}
	}
}

func (h *harness) compareResponse(fail func(string, ...any), c *baselineCase, resp *http.Response, body []byte) {
	if c.Response == nil {
		status, _ := strconv.Atoi(strings.Fields(c.Exchange[slices.IndexFunc(c.Exchange, func(l string) bool { return strings.HasPrefix(l, "< HTTP/") })])[2])
		if resp.StatusCode != status {
			fail("status %d, want %d", resp.StatusCode, status)
		}
		for _, l := range c.Exchange {
			name, value, _ := strings.Cut(strings.TrimPrefix(l, "< "), ": ")
			if strings.HasPrefix(l, "< ") && strings.Contains(strings.ToLower(resp.Header.Get("Trailer")+","), strings.ToLower(name)+",") && resp.Trailer.Get(name) != value {
				fail("trailer %s %q, want %q", name, resp.Trailer.Get(name), value)
			}
		}
		return
	}
	status, _ := strconv.Atoi(strings.Fields(c.Response.StatusLine)[1])
	if resp.StatusCode != status {
		fail("status %d, want %d", resp.StatusCode, status)
	}
	if loc := headerValue(c.Response.Headers, "Location"); resp.Header.Get("Location") != loc {
		fail("Location %q, want %q", resp.Header.Get("Location"), loc)
	}
	if status/100 != 2 && status != 101 && (strings.HasPrefix(c.Name, "auth-") || strings.HasPrefix(c.Name, "websocket-")) {
		// A refusal reaches the visitor as /forward-auth sent it, less Cookie
		// and the host's take headers.
		take := map[string]bool{"cookie": true}
		if !strings.Contains(c.Name, "lanonly") {
			take["remote-user"] = true
		}
		var want []string
		for _, l := range c.Response.Headers {
			if !take[headerID(strings.Split(l, ":")[0])] {
				want = append(want, l)
			}
		}
		var got []string
		for k, vs := range resp.Header {
			for _, v := range vs {
				got = append(got, k+": "+v)
			}
		}
		skip := []string{"date", "content-length", "connection", "transfer-encoding"}
		if g, w := normalize(got, skip...), normalize(want, skip...); !slices.Equal(g, w) {
			fail("response headers\n got: %q\nwant: %q", g, w)
		}
	}
	switch {
	case c.Response.BodyRawChunked != nil:
		raw := *c.Response.BodyRawChunked
		if string(body) != dechunk(raw) {
			fail("body %q, want %q", body, dechunk(raw))
		}
		_, trailers, _ := strings.Cut(raw, "\r\n0\r\n")
		for l := range strings.SplitSeq(strings.TrimSpace(trailers), "\r\n") {
			if name, value, ok := strings.Cut(l, ": "); ok && resp.Trailer.Get(name) != value {
				fail("trailer %s %q, want %q", name, resp.Trailer.Get(name), value)
			}
		}
	case c.Response.Body != nil && *c.Response.Body != "<the upstream's record, below>" && resp.Header.Get("Location") == "":
		if strings.TrimSpace(string(body)) != strings.TrimSpace(*c.Response.Body) {
			fail("body %q, want %q", body, *c.Response.Body)
		}
	}
}

// replayH2 sends what curl sent, as the case's exchange records it.
func (h *harness) replayH2(t *testing.T, c *baselineCase) (*http.Response, []byte, []string, string) {
	var method, target string
	var client []string
	for _, l := range c.Exchange {
		if !strings.HasPrefix(l, "> ") {
			continue
		}
		l = l[2:]
		if method == "" {
			f := strings.Fields(l)
			method, target = f[0], f[1]
			continue
		}
		client = append(client, l)
	}
	var reqBody io.Reader
	if _, data, ok := strings.Cut(c.Request.Curl, "--data-binary "); ok {
		reqBody = strings.NewReader(strings.Fields(data)[0])
	}
	host := headerValue(client, "Host")
	req, _ := http.NewRequest(method, "https://"+stripPort(host)+target, reqBody)
	req.Host = host
	for _, l := range client {
		name, value, _ := strings.Cut(l, ": ")
		if name != "Host" && name != "Content-Length" {
			req.Header.Add(name, value)
		}
	}
	resp, err := h.client(true).Do(req)
	if err != nil {
		t.Fatalf("%s: %v", c.Name, err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.ProtoMajor != 2 {
		t.Errorf("%s: %s, want HTTP/2", c.Name, resp.Proto)
	}
	return resp, body, client, target
}

// pathCase says whether a case is about paths, which the frontend passes on
// as sent where Traefik cleaned them and rewrote ; in a query to &.
func pathCase(c *baselineCase) bool {
	return strings.HasPrefix(c.Name, "path-") || strings.HasPrefix(c.Name, "kelso-prefix-")
}

// originForm is a request target as the frontend passes it on.
func originForm(target string) string {
	if strings.HasPrefix(target, "/") || target == "*" {
		return target
	}
	u, _ := url.Parse(target)
	return u.RequestURI()
}

func expectLine(c *baselineCase, server, line, target string) string {
	if !pathCase(c) || server == "auth" {
		return line
	}
	f := strings.Fields(line)
	return f[0] + " " + originForm(target) + " " + f[2]
}

// expectHeaders turns what Traefik's upstream received into what the
// frontend's should, one contract difference at a time.
func expectHeaders(c *baselineCase, server string, client []string, take map[string]bool, target string, traefik []string) []string {
	var out []string
	for _, l := range traefik {
		name, value, _ := strings.Cut(l, ": ")
		value = strings.ReplaceAll(value, "<client>", "127.0.0.1")
		id := headerID(name)
		switch {
		case id == "accept-encoding" && headerValue(client, "Accept-Encoding") == "":
			continue // Traefik adds gzip; the frontend adds nothing
		case id == "x-forwarded-server":
			continue // Traefik's own; the frontend does not set it
		case id == "forwarded":
			continue // a visitor's Forwarded is removed
		case server != "admin" && frontProxyHeaders[id] && id != "x-forwarded-for" && id != "x-real-ip":
			continue // so are its CF-Connecting-IP, Via and such, except for the admin page
		case id == "trailer":
			continue // request trailers are dropped, and so is their announcement
		case id == "x-kelso-gw-public" && server == "admin":
			continue // added below, for any spelling
		case id == "x-kelso-gw-admin" && server == "admin":
			value = testKey
		case strings.HasPrefix(id, "x-kelso-gw-") && id != "x-kelso-gw-public":
			continue // a visitor's X-Kelso-Gw-* is removed
		case id == "x-forwarded-port":
			value = "443" // Traefik took the Host header's port
		case id == "x-forwarded-proto":
			value = "https" // Traefik sent wss on a websocket upgrade
		case id == "cookie" && server == "echo":
			// The old proxy sent the visitor's cookies to routes with no sign-in.
			// Now every app gets only those /forward-auth answers with.
			if len(take) == 0 {
				if !strings.Contains(target, "/ok-identity/") {
					continue
				}
				value = "app_session=from-auth"
			}
			if value == "" {
				continue
			}
		case id == "cookie" && value == "":
			continue // an empty Cookie from /forward-auth is not copied
		case id == "host" && server == "auth":
			value = "main"
		case id == "x-forwarded-uri" && pathCase(c):
			value = originForm(target)
		}
		out = append(out, name+": "+value)
	}
	if server == "main" || server == "auth" {
		origin := "lan"
		for _, l := range client {
			if name, _, _ := strings.Cut(l, ":"); frontProxyHeaders[headerID(name)] {
				origin = "internet"
			}
		}
		out = append(out, "X-Kelso-Gw-Origin: "+origin, "X-Kelso-Gw-Via: direct")
	}
	if server == "auth" {
		out = append(out, "X-Real-Ip: 127.0.0.1") // Traefik left it out
	}
	if server == "admin" && slices.ContainsFunc(client, func(l string) bool {
		name, _, _ := strings.Cut(l, ":")
		return headerID(name) == "x-kelso-gw-public"
	}) {
		out = append(out, "X-Kelso-Gw-Public: 1") // the 443 marker, in one spelling
	}
	// Traefik drops every header spelled with _; the frontend drops only the
	// families it sets itself and the host's take headers.
	for _, l := range client {
		name, _, _ := strings.Cut(l, ":")
		id := headerID(name)
		if strings.Contains(name, "_") && !take[id] && !strings.HasPrefix(id, "x-forwarded-") && !strings.HasPrefix(id, "x-kelso-gw-") &&
			id != "x-real-ip" && (server == "admin" || !frontProxyHeaders[id]) {
			out = append(out, l)
		}
	}
	return normalize(out)
}

// normalize lower-cases header names and sorts, without the skipped names:
// the frontend, as Go, keeps neither the order nor the spelling of names.
func normalize(lines []string, skip ...string) []string {
	out := make([]string, 0, len(lines))
	for _, l := range lines {
		name, value, _ := strings.Cut(l, ":")
		if id := strings.ToLower(name); !slices.Contains(skip, id) {
			out = append(out, id+": "+strings.TrimSpace(value))
		}
	}
	slices.Sort(out)
	return out
}

func headerValue(lines []string, name string) string {
	for _, l := range lines {
		if n, v, ok := strings.Cut(l, ":"); ok && strings.EqualFold(n, name) {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

func dechunk(raw string) string {
	b, _ := io.ReadAll(httputil.NewChunkedReader(bytes.NewReader([]byte(raw))))
	return string(b)
}
