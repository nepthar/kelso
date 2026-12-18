//go:build live

package relay

import (
	"bufio"
	"context"
	"crypto/rand"
	"crypto/tls"
	"errors"
	"fmt"
	"log"
	"net"
	"net/netip"
	"os"
	"os/exec"
	"runtime"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nepthar/kelso/bouncer/tunnel"
)

const afterOutage = "after.example.com"

// SSH carries only the disposable key and test coordination. QUIC crosses
// the network directly. The local rehearsal runs the same worker in Docker.
func TestLiveHome(t *testing.T) {
	target := os.Getenv("BOUNCER_TARGET")
	if target == "" {
		t.Skip("run ./live.sh")
	}
	peer, err := netip.ParseAddrPort(target)
	if err != nil || !peer.Addr().Is4() || peer.Port() < 1024 {
		t.Fatal("expected IPv4 and an unprivileged UDP port")
	}
	duration, err := time.ParseDuration(os.Getenv("BOUNCER_DURATION"))
	if err != nil || duration <= 0 {
		t.Fatal("expected a positive duration")
	}
	outage := time.Duration(0)
	if raw := os.Getenv("BOUNCER_OUTAGE"); raw != "" {
		outage, err = time.ParseDuration(raw)
		if err != nil || outage < 0 {
			t.Fatal("invalid BOUNCER_OUTAGE")
		}
	}
	ctx, cancel := context.WithTimeout(t.Context(), duration+outage+5*time.Minute)
	defer cancel()
	args := []string{"-test.run=^TestLiveVPS$", "-test.timeout=" + (duration + outage + 4*time.Minute).String()}
	cmd := exec.CommandContext(ctx, os.Args[0], args...)
	if host := os.Getenv("BOUNCER_SSH"); host != "" {
		cmd = exec.CommandContext(ctx, "ssh", "-T", host, os.Getenv("BOUNCER_WORKER"), args[0], args[1])
	}
	cmd.Stderr = os.Stderr
	in, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() {
		in.Close()
		if cmd.ProcessState == nil {
			cancel()
			cmd.Wait()
		}
	}()
	secret := rand.Text() + rand.Text()
	fmt.Fprintln(in, secret, peer.Port(), duration)

	var client *tunnel.Client
	var link network
	addr := link.start(t, target)
	state := tunnel.State{Limit: tunnel.MaxSlots, Names: []string{site}}
	set := func(s tunnel.State) {
		if err := client.Set(s); err != nil {
			t.Fatal(err)
		}
	}
	scan := bufio.NewScanner(out)
	complete := false
	for scan.Scan() {
		event := scan.Text()
		t.Log(event)
		switch event {
		case "ready":
			client, err = tunnel.Start(t.Context(), tunnel.Config{Relay: addr, Key: secret, Logger: log.Default()})
			if err != nil {
				t.Fatal(err)
			}
			echoHome(t, client)
			set(state)
		case "block":
			wait(t, func() bool { return client.Status().Closed["full"] == 1 })
			set(tunnel.State{Limit: tunnel.MaxSlots, Names: state.Names, Filters: []tunnel.Filter{{ID: "one", CIDRs: []netip.Prefix{netip.MustParsePrefix("127.0.0.1/32")}}}})
		case "unblock":
			wait(t, func() bool { return client.Status().Dropped["one"] == 16 })
			set(state)
		case "loss":
			link.loss.Store(true)
		case "clear":
			link.loss.Store(false)
			if link.dropped.Load() == 0 {
				t.Fatal("packet loss was not exercised")
			}
			t.Logf("discarded %d UDP packets", link.dropped.Load())
		case "cut":
			if client.Status().Since.IsZero() {
				t.Fatal("tunnel already down before cut")
			}
			link.offline.Store(true)
			start := time.Now()
			for !client.Status().Since.IsZero() {
				if time.Since(start) > 45*time.Second {
					t.Fatal("silent tunnel stayed up")
				}
				time.Sleep(100 * time.Millisecond)
			}
			t.Logf("home noticed silent loss after %s", time.Since(start))
			for _, name := range []string{"stale.example.com", afterOutage} {
				set(tunnel.State{Limit: tunnel.MaxSlots, Names: []string{name}})
			}
			time.Sleep(max(0, outage-time.Since(start)))
			if _, err := fmt.Fprintln(in, "down"); err != nil {
				t.Fatal(err)
			}
		case "restore":
			link.offline.Store(false)
		case "complete":
			if status := client.Status(); status.Closed["full"] != 1 || status.Dropped["one"] != 16 {
				t.Fatal("lost or duplicated counters across reconnect", status)
			}
			complete = true
		}
	}
	if err := scan.Err(); err != nil {
		t.Fatal(err)
	}
	if err := cmd.Wait(); err != nil {
		t.Fatal(err)
	}
	if !complete {
		t.Fatal("incomplete VPS run")
	}
}

// Only the test client's UDP packets pass through this switch. Give each
// redial a fresh upstream socket, as a home router would after restarting.
type network struct {
	offline, loss atomic.Bool
	dropped       atomic.Int64
}

func (n *network) start(t *testing.T, target string) string {
	peer, err := net.ResolveUDPAddr("udp4", target)
	if err != nil {
		t.Fatal(err)
	}
	local, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { local.Close() })
	go func() {
		var up *net.UDPConn
		var home netip.AddrPort
		defer func() {
			if up != nil {
				up.Close()
			}
		}()
		buf := make([]byte, 65535)
		for packet := 1; ; packet++ {
			size, from, err := local.ReadFromUDPAddrPort(buf)
			if err != nil {
				return
			}
			if n.offline.Load() {
				continue
			}
			if from != home {
				next, err := net.DialUDP("udp4", nil, peer)
				if err != nil {
					return
				}
				if up != nil {
					up.Close()
				}
				home, up = from, next
				go func() {
					b := make([]byte, 65535)
					for {
						size, err := next.Read(b)
						if err != nil {
							return
						}
						if !n.offline.Load() {
							local.WriteToUDPAddrPort(b[:size], from)
						}
					}
				}()
			}
			if n.loss.Load() && packet%50 == 0 {
				n.dropped.Add(1)
				continue
			}
			if _, err := up.Write(buf[:size]); errors.Is(err, net.ErrClosed) {
				return
			}
		}
	}()
	return local.LocalAddr().String()
}

func TestLiveVPS(t *testing.T) {
	if len(os.Args) < 2 || os.Args[1] != "-test.run=^TestLiveVPS$" {
		t.Skip("worker only")
	}
	var secret string
	var port int
	input := bufio.NewReader(os.Stdin)
	var raw string
	if _, err := fmt.Fscan(input, &secret, &port, &raw); err != nil {
		t.Fatal(err)
	}
	duration, err := time.ParseDuration(raw)
	if err != nil || port < 1024 || port > 65535 {
		t.Fatal("bad run parameters")
	}
	addr := fmt.Sprintf("0.0.0.0:%d", port)
	const slots = DefaultSlots
	r, stop := start(t, addr, secret, slots)
	waitRoute := func(name string) {
		t.Helper()
		until := time.Now().Add(time.Minute)
		for !r.HasRoute(name) {
			if time.Now().After(until) {
				t.Fatalf("no route for %s", name)
			}
			time.Sleep(100 * time.Millisecond)
		}
	}
	fmt.Println("ready")
	waitRoute(site)
	_, cfg := certificates(t)
	visitors := make([]*tls.Conn, slots)
	source := func(i int) net.IP { return net.IPv4(127, 0, 0, byte(1+i%16)) }
	parallel := func(fn func(int) error) {
		var wg sync.WaitGroup
		sem := make(chan struct{}, 16)
		for i := range visitors {
			sem <- struct{}{}
			wg.Go(func() {
				defer func() { <-sem }()
				if err := fn(i); err != nil {
					t.Errorf("visitor %d: %v", i, err)
				}
			})
		}
		wg.Wait()
		if t.Failed() {
			t.FailNow()
		}
	}
	fill := func() {
		parallel(func(i int) error {
			if visitors[i] != nil {
				return nil
			}
			v, err := connectVisitor(r.TLSAddr(), cfg, source(i))
			visitors[i] = v
			return err
		})
		if n := active(r); n != slots {
			t.Fatalf("only %d slots occupied", n)
		}
	}
	pulse := func() {
		parallel(func(i int) error { return exchange(visitors[i], []byte(fmt.Sprintf("visitor-%d", i))) })
	}
	closeAll := func() {
		for i, v := range visitors {
			if v != nil {
				v.Close()
				visitors[i] = nil
			}
		}
	}
	defer closeAll()
	fill()
	if v, err := connectVisitor(r.TLSAddr(), cfg, source(0)); err == nil {
		v.Close()
		t.Fatal("admitted visitor 257")
	}
	fmt.Println("block")
	wait(t, func() bool { return active(r) == 240 })
	for i := 0; i < slots; i += 16 {
		expectClosed(t, visitors[i])
		visitors[i].Close()
		visitors[i] = nil
	}
	fmt.Println("unblock")
	wait(t, func() bool { r.mu.Lock(); defer r.mu.Unlock(); return r.state != nil && len(r.state.Filters) == 0 })
	fill()
	fmt.Printf("holding %d active TLS streams\n", slots)
	fmt.Println("loss")
	end := time.Now().Add(duration)
	for round := 0; ; round++ {
		pulse()
		if n := active(r); n != slots {
			t.Fatalf("%d active", n)
		}
		if round%12 == 0 {
			var m runtime.MemStats
			runtime.ReadMemStats(&m)
			fmt.Printf("round %d: %d goroutines, %d MiB heap (relay and visitors)\n", round, runtime.NumGoroutine(), m.HeapAlloc>>20)
		}
		if time.Now().After(end) {
			break
		}
		time.Sleep(min(5*time.Second, time.Until(end)))
	}
	fmt.Println("clear")
	fmt.Println("restarting relay at capacity")
	stop()
	for _, v := range visitors {
		expectClosed(t, v)
	}
	closeAll()
	r, stop = start(t, addr, secret, slots)
	waitRoute(site)
	fill()
	pulse()
	fmt.Println("cut")
	var down string
	if _, err := fmt.Fscan(input, &down); err != nil || down != "down" {
		t.Fatal("home did not time out")
	}
	wait(t, func() bool { return !r.HasRoute(site) && active(r) == 0 })
	closeAll()
	fmt.Println("restore")
	waitRoute(afterOutage)
	if r.HasRoute(site) || r.HasRoute("stale.example.com") {
		t.Fatal("stale state after outage")
	}
	cfg.ServerName = afterOutage
	fill()
	pulse()
	closeAll()
	wait(t, func() bool { return active(r) == 0 })
	stop()
	fmt.Println("complete")
}
