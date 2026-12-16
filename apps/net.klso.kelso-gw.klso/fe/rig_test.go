package main

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/nepthar/kelso/bouncer/testkit"
)

const (
	rigPassword = "rig-password"
	rigToken    = "rig-api-token"
)

// rig is the whole gateway on loopback: this frontend, the real controller
// from ../gw and a real relay. It publishes open.example.com, gated.example.com
// (behind a sign-in) and lan.example.com (Internet off).
type rig struct {
	*ways
	cookie string // a signed-in admin's
}

func newRig(t *testing.T) *rig {
	if _, err := exec.LookPath("uv"); err != nil {
		t.Fatal("the controller runs with uv, which is not installed: https://docs.astral.sh/uv/")
	}
	visitor, admin, metrics := closedPort(t), closedPort(t), closedPort(t)
	r := &rig{ways: newWays(t, map[string][]string{"example.com": {goodCAA}}, func(f *Frontend) {
		f.controller, f.admin = &url.URL{Scheme: "http", Host: visitor}, &url.URL{Scheme: "http", Host: admin}
	})}
	port := func(addr string) string { _, p, _ := strings.Cut(addr, ":"); return p }
	logger, lines := testkit.Logger(t, "controller: ")
	c := exec.Command("uv", "run", "--quiet", "python", "../tests/rig.py")
	c.Dir = "../gw"
	c.Env = append(os.Environ(),
		"RIG_DATA="+t.TempDir(), "RIG_CONTROL="+r.control, "RIG_APP="+r.echo.url.Host,
		"RIG_PORTS="+strings.Join([]string{port(visitor), port(admin), port(metrics)}, ","),
		"RIG_RELAY="+r.quic, "RIG_PIN=sha256:"+r.relay.Pin(),
		"RIG_WEB_LABEL="+strings.TrimSuffix(serverName, ".example.com"),
		"RIG_LINK_KEY="+testKey, "RIG_PASSWORD="+rigPassword, "RIG_API_TOKEN="+rigToken)
	c.Stdout, c.Stderr = logger.Writer(), logger.Writer()
	// Its own group: Ctrl-C reaches it by its stdin closing, after the rig is told.
	c.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	stdin, err := c.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Start(); err != nil {
		t.Fatal(err)
	}
	exited := make(chan struct{})
	go func() { c.Wait(); close(exited) }()
	t.Cleanup(func() { stdin.Close(); <-exited })

	// Past testkit.Eventually's limit: the first run installs the packages.
	for deadline := time.Now().Add(2 * time.Minute); r.relayNames()["gated.example.com"]["relay"] != "accepted"; time.Sleep(20 * time.Millisecond) {
		select {
		case <-exited:
			t.Fatalf("the controller stopped:\n%s", lines.String())
		default:
		}
		if time.Now().After(deadline) || lines.Contains("the frontend refused it") {
			t.Fatalf("the relay has not taken the apps: %v\n%s", r.status(), lines.String())
		}
	}
	resp, _ := r.adminPost("/admin/sign-in", "password", rigPassword)
	for _, k := range resp.Cookies() {
		r.cookie = k.Name + "=" + k.Value
	}
	if r.cookie == "" {
		t.Fatalf("the admin sign-in answered %d", resp.StatusCode)
	}
	return r
}

func (r *rig) adminPost(path string, form ...string) (*http.Response, string) {
	r.t.Helper()
	values := url.Values{}
	for i := 0; i < len(form); i += 2 {
		values.Add(form[i], form[i+1])
	}
	req, _ := http.NewRequest("POST", "https://"+r.admin+path, strings.NewReader(values.Encode()))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("Origin", "https://"+r.admin)
	req.Header.Set("Cookie", r.cookie)
	c := r.client(false)
	c.Transport.(*http.Transport).DialContext = nil // the admin listener, not the visitors'
	resp, err := c.Do(req)
	if err != nil {
		r.t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return resp, string(body)
}

// TestRig serves the rig for trying things by hand: run it as `./dev.sh rig`.
func TestRig(t *testing.T) {
	file := os.Getenv("KELSO_GW_RIG")
	if file == "" {
		t.Skip("runs until stopped; use ./dev.sh rig")
	}
	r := newRig(t)
	commands := fmt.Sprintf(`# The kelso-gw rig's commands. Each passes extra arguments on to curl.
lan()   { curl -sk --connect-to ::%[1]s "$@"; }
relay() { curl -sk --connect-to ::%[2]s "$@"; }
web()   { web_ip=$1 web_host=$2 web_path=$3; shift 3
          curl -sk --connect-to ::%[1]s -H "CF-Connecting-IP: $web_ip" -H "Host: $web_host" "https://%[6]s$web_path" "$@"; }
admin() { admin_path=$1; shift; curl -sk -H 'Origin: https://%[3]s' -H 'Cookie: %[4]s' "https://%[3]s$admin_path" "$@"; }
api()   { api_path=$1; shift; curl -sk -H 'Authorization: Bearer %[5]s' -H 'Content-Type: application/json' "https://%[3]s$api_path" "$@"; }
`, r.visitors, r.relay.TLSAddr(), r.admin, r.cookie, rigToken, serverName)
	if err := os.WriteFile(file, []byte(commands), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.Remove(file) })
	fmt.Printf(`
The gateway is up. Apps: open, gated (passcode %[1]s) and lan (Internet off), under example.com.
Admin page: https://%[2]s/admin (password %[1]s)

In another shell: . %[3]s
  lan https://open.example.com/               a visitor at home
  relay https://open.example.com/             a visitor through the relay, from 127.0.0.1
  web 203.0.113.7 open.example.com /          a visitor from any address, through a web gateway
  admin /admin/rules -d path=/x -d path_is=exact
  api /api/rules

Stop it with Ctrl-C, or by killing process %[4]d.
`, rigPassword, r.admin, file, os.Getpid())
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	<-ctx.Done()
}

// Each half's own tests fake the other, so only this sees them disagree.
func TestBothHalves(t *testing.T) {
	r := newRig(t)
	relayed := func(url string) int {
		resp, _, err := r.getVia(r.throughRelay(false, ""), url)
		if err != nil {
			return 0 // the relay dropped the connection
		}
		return resp.StatusCode
	}
	expect := func(when, url string, want int) {
		t.Helper()
		if got := relayed(url); got != want {
			t.Errorf("%s: %s through the relay is %d, want %d", when, url, got, want)
		}
	}
	const open = "https://open.example.com"
	expect("no rules", open+"/", 200)
	expect("no sign-in", "https://gated.example.com/", 401)
	expect("Internet off", "https://lan.example.com/", 0)
	if resp, _ := r.get("https://lan.example.com/"); resp.StatusCode != 200 {
		t.Errorf("a LAN visitor to the LAN app: %d", resp.StatusCode)
	}

	// Whatever the controller stores the frontend must take, or no later
	// change reaches it.
	for _, path := range []string{"/wp-login.php", "/WP-", "/a%3Fb", "/a%23b", "/caf%C3%A9", "/café", "/a%20b", "/İ",
		"/a?b", "/a#b", "/%2541", "/x/%252e%252e/", "/cgi-bin/.%2e/", "//a", "/a%2Fb", "/a;b", "/%ff", "/%00", "/%zz", "/\x01"} {
		if resp, body := r.adminPost("/admin/rules", "path", path, "path_is", "exact"); resp.StatusCode != 303 && resp.StatusCode != 400 {
			t.Errorf("a rule for %q: %d %s", path, resp.StatusCode, body)
		}
	}
	expect("rules on other paths", open+"/", 200)
	expect("an exact rule", open+"/wp-login.php", 403)
	expect("an exact rule, encoded", open+"/%77p-login.php", 403)
	expect("an exact rule", open+"/wp-login.php/x", 200)
	if resp, _ := r.get(open + "/wp-login.php"); resp.StatusCode != 200 {
		t.Errorf("a rule stopped a LAN visitor: %d", resp.StatusCode)
	}

	r.adminPost("/admin/rules", "addresses", "127.0.0.1")
	testkit.Eventually(t, "the relay to drop a blocked address", func() bool { return relayed(open+"/") == 0 })
	for _, rule := range r.status()["rules"].([]any) {
		r.adminPost("/admin/rules/" + rule.(map[string]any)["id"].(string) + "/end")
	}
	testkit.Eventually(t, "the ended rules to stop", func() bool { return relayed(open+"/wp-login.php") == 200 })
}
