package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/cookiejar"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/nepthar/kelso/apps/kelso-gw/fe/testkit"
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
	data   string
	cookie string // a signed-in admin's
}

func newRig(t *testing.T) *rig {
	// The controller's ports, held until it starts so nothing else takes them.
	var held []net.Listener
	var addrs, ports []string
	for range 3 {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		defer ln.Close()
		_, port, _ := net.SplitHostPort(ln.Addr().String())
		held, addrs, ports = append(held, ln), append(addrs, ln.Addr().String()), append(ports, port)
	}
	r := &rig{data: t.TempDir(), ways: newWays(t, func(f *Frontend) {
		f.controller, f.admin = &url.URL{Scheme: "http", Host: addrs[0]}, &url.URL{Scheme: "http", Host: addrs[1]}
	})}
	logger, lines := testkit.Logger(t, "controller: ")
	var c *exec.Cmd
	if env := os.Getenv("UV_PROJECT_ENVIRONMENT"); env != "" {
		if py := filepath.Join(env, "bin", "python"); func() bool { _, err := os.Stat(py); return err == nil }() {
			c = exec.Command(py, "../tests/rig.py")
		}
	}
	if c == nil {
		if _, err := exec.LookPath("uv"); err != nil {
			t.Fatal("the controller runs with uv, which is not installed: https://docs.astral.sh/uv/")
		}
		c = exec.Command("uv", "run", "--quiet", "python", "../tests/rig.py")
	}
	c.Dir = "../gw"
	c.Env = append(os.Environ(),
		"RIG_DATA="+r.data, "RIG_CONTROL="+r.control, "RIG_APP="+r.echo.url.Host,
		"RIG_PORTS="+strings.Join(ports, ","),
		"RIG_RELAY="+r.quic, "RIG_RELAY_KEY="+relayKey,
		"RIG_CAA="+goodCAA,
		"RIG_WEB_LABEL="+strings.TrimSuffix(serverName, ".example.com"),
		"RIG_LINK_KEY="+testKey, "RIG_PASSWORD="+rigPassword, "RIG_API_TOKEN="+rigToken)
	if os.Getenv("UV_PROJECT_ENVIRONMENT") == "" {
		// As dev.sh does: an environment inside the bundle would stop it from loading.
		cache, err := os.UserHomeDir()
		if err != nil {
			t.Fatal(err)
		}
		bundle, _ := filepath.Abs("..")
		c.Env = append(c.Env, "UV_PROJECT_ENVIRONMENT="+filepath.Join(cache, ".cache", "kelso-gw", "venv-go"+strings.ReplaceAll(bundle, "/", "-")))
	}
	c.Stdout, c.Stderr = logger.Writer(), logger.Writer()
	// Its own group: Ctrl-C reaches it by its stdin closing, after the rig is told.
	c.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	stdin, err := c.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	for _, ln := range held {
		ln.Close()
	}
	if err := c.Start(); err != nil {
		t.Fatal(err)
	}
	exited := make(chan struct{})
	go func() { c.Wait(); close(exited) }()
	t.Cleanup(func() {
		stdin.Close()
		select {
		case <-exited:
		case <-time.After(10 * time.Second):
			syscall.Kill(-c.Process.Pid, syscall.SIGKILL)
			<-exited
		}
	})

	// The controller sends the routes before it listens, so a sign-in shows it
	// is ready. Past testkit.Eventually's limit: the first run installs packages.
	ready := func() bool {
		names := r.relayNames()
		for _, name := range []string{"open", "gated", "home"} {
			if names[name+".example.com"]["relay"] != "accepted" {
				return false
			}
		}
		resp, _ := r.adminPost("/admin/sign-in", "password", rigPassword)
		for _, k := range resp.Cookies() {
			r.cookie = k.Name + "=" + k.Value
		}
		return r.cookie != ""
	}
	for deadline := time.Now().Add(2 * time.Minute); !ready(); time.Sleep(20 * time.Millisecond) {
		select {
		case <-exited:
			t.Fatalf("the controller stopped:\n%s", lines.String())
		default:
		}
		if time.Now().After(deadline) || lines.Contains("the frontend refused it") {
			t.Fatalf("the gateway is not ready: %v\n%s", r.status(), lines.String())
		}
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
	dir := os.Getenv("KELSO_GW_RIG")
	if dir == "" {
		t.Skip("runs until stopped; use ./dev.sh rig")
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	file := filepath.Join(dir, "rig.sh")
	r := newRig(t)
	commands := fmt.Sprintf(`# The kelso-gw rig's commands. Each passes extra arguments on to curl.
lan()   { curl -sk --connect-to ::%[1]s "$@"; }
relay() { curl -sk --connect-to ::%[2]s "$@"; }
web()   { web_ip=$1 web_host=$2 web_path=$3; shift 3
          curl -sk --connect-to ::%[7]s -H "CF-Connecting-IP: $web_ip" -H "Host: $web_host" "https://%[6]s$web_path" "$@"; }
admin() { admin_path=$1; shift; curl -sk -H 'Origin: https://%[3]s' -H 'Cookie: %[4]s' "https://%[3]s$admin_path" "$@"; }
api()   { api_path=$1; shift; curl -sk -H 'Authorization: Bearer %[5]s' -H 'Content-Type: application/json' "https://%[3]s$api_path" "$@"; }
`, r.visitors, r.relay.TLSAddr(), r.admin, r.cookie, rigToken, serverName, r.proxy)
	if err := os.WriteFile(file, []byte(commands), 0o600); err != nil {
		t.Fatal(err)
	}
	fmt.Printf(`
The gateway is up. Apps: open, gated (domain account rig, password %[1]s) and lan (Internet off), under example.com.
Admin page: https://%[2]s/admin (password %[1]s)

In another shell: . %[3]s
  lan https://open.example.com/               a visitor at home
  relay https://open.example.com/             a visitor through the relay, from 127.0.0.1
  web 203.0.113.7 open.example.com /          a visitor from any address, through a source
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
		c := r.throughRelay(false, "")
		// Left open, they would reach the relay's limit for one address.
		defer c.CloseIdleConnections()
		resp, _, err := r.getVia(c, url)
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
	// The Rules page's test, from the gateway through the frontend's preview.
	tested := func(form ...string) (found struct {
		Ready             bool
		Examined, Matched int
		Rows              []struct {
			Host  string
			Met   []string
			Match bool
		}
	}) {
		t.Helper()
		resp, body := r.adminPost("/admin/rules/test", form...)
		if err := json.Unmarshal([]byte(body), &found); err != nil || resp.StatusCode != 200 {
			t.Fatalf("the rule test: %d %s", resp.StatusCode, body)
		}
		return found
	}
	if got := tested(); got.Ready || got.Examined != 0 || len(got.Rows) != 0 {
		t.Errorf("the rule test before any request: %+v", got)
	}
	const open = "https://open.example.com"
	expect("no rules", open+"/", 200)
	expect("no sign-in", "https://gated.example.com/", 401)
	if got := tested("path", "/", "path_is", "exact", "hosts", "open.example.com"); !got.Ready || got.Examined != 2 || got.Matched != 1 || len(got.Rows) != 2 ||
		got.Rows[0].Host != "gated.example.com" || got.Rows[0].Match || fmt.Sprint(got.Rows[0].Met) != "[path]" || !got.Rows[1].Match || len(got.Rows[1].Met) != 2 {
		t.Errorf("the rule test after two requests: %+v", got)
	}
	if got := tested(); got.Ready || got.Examined != 2 || got.Matched != 0 || len(got.Rows) != 2 {
		t.Errorf("the rule test with no condition: %+v", got)
	}
	expect("Internet off", "https://lan.example.com/", 0)
	if resp, _ := r.get("https://lan.example.com/"); resp.StatusCode != 200 {
		t.Errorf("a LAN visitor to the LAN app: %d", resp.StatusCode)
	}

	fromWeb := func(address string) int {
		return r.fromConnector(serverName, "GET / HTTP/1.1\r\nHost: open.example.com\r\nCF-Connecting-IP: "+address+"\r\nConnection: close\r\n\r\n").StatusCode
	}

	const gated = "https://gated.example.com/"
	signIn := func(password string) *http.Response {
		t.Helper()
		browser := r.throughRelay(false, "")
		browser.Jar, _ = cookiejar.New(nil)
		resp, _, err := r.getVia(browser, gated+"x", "Accept", "text/html")
		if err != nil {
			t.Fatal(err)
		}
		form := resp.Request.URL.Query()
		form.Set("username", "rig")
		form.Set("password", password)
		submit := func(form url.Values) *http.Response {
			req, _ := http.NewRequest("POST", "https://home.example.com/domain-sign-in", strings.NewReader(form.Encode()))
			req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
			req.Header.Set("Origin", "https://home.example.com")
			resp, err := browser.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			return resp
		}
		resp = submit(form)
		body, err := io.ReadAll(resp.Body)
		resp.Body.Close()
		if err != nil {
			t.Fatal(err)
		}
		match := regexp.MustCompile(`name="challenge" value="([^"]+)"`).FindSubmatch(body)
		if match == nil {
			t.Fatal("missing authenticator challenge")
		}
		code, err := os.ReadFile(filepath.Join(r.data, "code"))
		if err != nil {
			t.Fatal(err)
		}
		resp = submit(url.Values{"challenge": {string(match[1])}, "code": {string(code)}})
		resp.Body.Close()
		return resp
	}
	if resp := signIn(rigPassword); resp.StatusCode != 200 || resp.Request.URL.String() != gated+"x" {
		t.Errorf("signing in through the relay ended at %s with %d", resp.Request.URL, resp.StatusCode)
	}
	login, err := r.throughRelay(false, "").Post(gated+"login", "application/json", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	login.Body.Close()
	if login.StatusCode != http.StatusOK {
		t.Fatalf("native app login through relay: %d", login.StatusCode)
	}
	admin := r.client(false)
	admin.Transport.(*http.Transport).DialContext = nil
	testkit.Eventually(t, "the login result in the Auth Log", func() bool {
		_, body, err := r.getVia(admin, "https://"+r.admin+"/admin/status/now", "Cookie", r.cookie)
		return err == nil && strings.Contains(body, "App login") && strings.Contains(body, ">gated.example.com<") && strings.Contains(body, "Accepted") && strings.Contains(body, ">200<")
	})
	// One network adds 20 at most, however many it sends.
	lockedDown := func() bool {
		return r.web("203.0.113.10", "gated.example.com", "GET", "/", "").StatusCode == http.StatusTooManyRequests
	}
	for range 25 {
		r.web("203.0.113.9", "gated.example.com", "GET", "/login", "")
	}
	for n := range 40 {
		if n > 14 && lockedDown() {
			break
		}
		for range 20 {
			r.web(fmt.Sprintf("198.51.%d.9", n), "gated.example.com", "GET", "/login", "")
		}
	}
	testkit.Eventually(t, "lockdown at the gateway", lockedDown)
	testkit.Eventually(t, "lockdown at relay", func() bool { return relayed(gated) == 0 })
	expect("lockdown on another app", open+"/", 200)
	if got := r.web("203.0.113.10", "gated.example.com", "GET", "/", "").StatusCode; got != 429 {
		t.Errorf("source during lockdown: %d", got)
	}
	if resp, _ := r.get(gated); resp.StatusCode != 401 {
		t.Errorf("LAN during lockdown: %d", resp.StatusCode)
	}
	r.adminPost("/admin/lockdowns/lift", "key", "net.klso.gated")
	testkit.Eventually(t, "lockdown lifted at relay", func() bool { return relayed(gated) == 401 })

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

	r.adminPost("/admin/rules", "addresses", "203.0.113.0/24")
	if blocked, other := fromWeb("203.0.113.7"), fromWeb("198.51.100.1"); blocked != 403 || other != 200 {
		t.Errorf("through a source a blocked address got %d, want 403, and another %d, want 200", blocked, other)
	}
	r.adminPost("/admin/rules", "addresses", "127.0.0.1")
	testkit.Eventually(t, "the relay to drop a blocked address", func() bool { return relayed(open+"/") == 0 })
	for _, rule := range r.status()["rules"].([]any) {
		r.adminPost("/admin/rules/" + rule.(map[string]any)["id"].(string) + "/end")
	}
	testkit.Eventually(t, "the ended rules to stop", func() bool { return relayed(open+"/wp-login.php") == 200 })

	// Last, as it turns the relay's visitor away for a minute.
	hammer := r.throughRelay(false, "")
	for range shedAt {
		if resp, _, err := r.getVia(hammer, gated); err != nil || resp.StatusCode == 429 {
			break
		}
	}
	expect("an address that hammers one app, on another", open+"/", 429)
	expect("and on the sign-in page", "https://home.example.com/", 429)
	if got := fromWeb("203.0.113.11"); got != 200 {
		t.Errorf("another address meanwhile: %d", got)
	}
	if resp, _ := r.get(open + "/"); resp.StatusCode != 200 {
		t.Errorf("the LAN meanwhile: %d", resp.StatusCode)
	}
}
