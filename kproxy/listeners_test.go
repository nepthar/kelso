package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func freePort(t *testing.T, network string) int {
	t.Helper()
	if network == "udp" {
		pc, err := net.ListenPacket("udp4", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		defer pc.Close()
		return pc.LocalAddr().(*net.UDPAddr).Port
	}
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	return ln.Addr().(*net.TCPAddr).Port
}

func listenerProxy(t *testing.T) *Proxy {
	e := newEngine(time.Second, nil)
	p := &Proxy{
		engine: e, stats: newStats(), dial: (&net.Dialer{}).DialContext,
		slots: make(chan struct{}, 8), ingressSlots: make(chan struct{}, 8),
		bind:     "127.0.0.1",
		addrs:    map[portKey]string{{false, httpPort}: "127.0.0.1:0", {false, httpsPort}: "127.0.0.1:0"},
		reserved: map[portKey]string{},
	}
	e.prepare = p.prepare
	t.Cleanup(func() { p.apply(&Rules{}) })
	return p
}

func tcpEcho(t *testing.T) string {
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func() {
				c.Write([]byte("hi:")) // the server speaks first
				io.Copy(c, c)
				c.Close()
			}()
		}
	}()
	return ln.Addr().String()
}

func udpEcho(t *testing.T) string {
	pc, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pc.Close() })
	go func() {
		buf := make([]byte, 1500)
		for {
			n, from, err := pc.ReadFrom(buf)
			if err != nil {
				return
			}
			pc.WriteTo(append([]byte("echo:"), buf[:n]...), from)
		}
	}()
	return pc.LocalAddr().String()
}

func TestTCPAndUDPRulesForward(t *testing.T) {
	p := listenerProxy(t)
	// The echoes listen first: a port freePort just let go can be the next one handed out.
	tcpTo, udpTo := tcpEcho(t), udpEcho(t)
	tcpPort, udpPort := freePort(t, "tcp"), freePort(t, "udp")
	err := p.engine.Replace(rules(DefaultDeny,
		fmt.Sprintf("tcp :%d redis %s", tcpPort, tcpTo),
		fmt.Sprintf("udp :%d cam %s", udpPort, udpTo),
	))
	if err != nil {
		t.Fatal(err)
	}

	c, err := net.Dial("tcp4", fmt.Sprintf("127.0.0.1:%d", tcpPort))
	if err != nil {
		t.Fatal(err)
	}
	c.Write([]byte("ping"))
	c.(*net.TCPConn).CloseWrite()
	got, _ := io.ReadAll(c)
	c.Close()
	if string(got) != "hi:ping" {
		t.Fatalf("tcp: got %q", got)
	}

	u, err := net.Dial("udp4", fmt.Sprintf("127.0.0.1:%d", udpPort))
	if err != nil {
		t.Fatal(err)
	}
	defer u.Close()
	u.SetDeadline(time.Now().Add(2 * time.Second))
	u.Write([]byte("frame"))
	buf := make([]byte, 100)
	n, err := u.Read(buf)
	if err != nil || string(buf[:n]) != "echo:frame" {
		t.Fatalf("udp: got %q, %v", buf[:n], err)
	}

	s := p.stats.Snapshot()
	tc, uc := s["redis"][fmt.Sprintf("tcp :%d", tcpPort)], s["cam"][fmt.Sprintf("udp :%d", udpPort)]
	if tc.Allowed != 1 || tc.BytesOut != 4 || tc.BytesIn != 7 || uc.Allowed != 1 || uc.BytesOut != 5 || uc.BytesIn != 10 {
		t.Fatalf("stats: %+v", s)
	}

	if err := p.engine.Remove(KindTCP, tcpPort, "redis"); err != nil {
		t.Fatal(err)
	}
	if c, err := net.DialTimeout("tcp4", fmt.Sprintf("127.0.0.1:%d", tcpPort), time.Second); err == nil {
		c.Close()
		t.Fatal("port still open after its rule was removed")
	}
}

func TestIngressRelaysIn(t *testing.T) {
	p := listenerProxy(t)
	// The echoes listen first: a port freePort just let go can be the next one handed out.
	tcpTo, udpTo := tcpEcho(t), udpEcho(t)
	tcpPort, udpPort := freePort(t, "tcp"), freePort(t, "udp")
	err := p.engine.Replace(rules(DefaultDeny,
		fmt.Sprintf("ingress tcp :%d web %s", tcpPort, tcpTo),
		fmt.Sprintf("ingress udp :%d dns %s", udpPort, udpTo),
	))
	if err != nil {
		t.Fatal(err)
	}
	c, err := net.Dial("tcp4", fmt.Sprintf("127.0.0.1:%d", tcpPort))
	if err != nil {
		t.Fatal(err)
	}
	c.Write([]byte("in"))
	c.(*net.TCPConn).CloseWrite()
	got, _ := io.ReadAll(c)
	c.Close()
	if string(got) != "hi:in" {
		t.Fatalf("tcp: got %q", got)
	}

	// Two clients, so replies have to find their way back to the right one.
	for _, msg := range []string{"one", "two"} {
		u, err := net.Dial("udp4", fmt.Sprintf("127.0.0.1:%d", udpPort))
		if err != nil {
			t.Fatal(err)
		}
		defer u.Close()
		u.SetDeadline(time.Now().Add(2 * time.Second))
		u.Write([]byte(msg))
		buf := make([]byte, 100)
		n, err := u.Read(buf)
		if err != nil || string(buf[:n]) != "echo:"+msg {
			t.Fatalf("udp %s: got %q, %v", msg, buf[:n], err)
		}
	}

	s := p.stats.Snapshot()
	if s["web"][fmt.Sprintf("ingress tcp :%d", tcpPort)].Allowed != 1 ||
		s["dns"][fmt.Sprintf("ingress udp :%d", udpPort)].Allowed != 2 {
		t.Fatalf("stats: %+v", s)
	}
	if p.engine.Resolves("web") {
		t.Fatal("DNS answers an ingress name")
	}
}

func TestReservedPortsAreRefused(t *testing.T) {
	p := listenerProxy(t)
	p.reserved[portKey{true, 5353}] = "dns"
	err := p.engine.Replace(rules(DefaultDeny, "udp :5353 mdns 224.0.0.251:5353"))
	if err == nil || !strings.Contains(err.Error(), "kproxy can't add a udp listener on port 5353 because it already has a dns listener") {
		t.Fatalf("got %v", err)
	}
}

func TestBindFailureOpensNothing(t *testing.T) {
	p := listenerProxy(t)
	busy, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer busy.Close()
	free := freePort(t, "tcp")
	err = p.engine.Replace(rules(DefaultDeny,
		fmt.Sprintf("tls :%d a.com", free),
		fmt.Sprintf("tls :%d b.com", busy.Addr().(*net.TCPAddr).Port),
	))
	if err == nil {
		t.Fatal("expected a bind error")
	}
	if p.engine.loaded() {
		t.Fatal("rules published despite the bind error")
	}
	if len(p.open) != 0 {
		t.Fatalf("left open: %v", p.open)
	}
}

func TestUDPTargetChangeUpdatesExistingClient(t *testing.T) {
	p := listenerProxy(t)
	echo := func(prefix string) string {
		pc, err := net.ListenPacket("udp4", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { pc.Close() })
		go func() {
			buf := make([]byte, 1500)
			for {
				n, from, err := pc.ReadFrom(buf)
				if err != nil {
					return
				}
				pc.WriteTo(append([]byte(prefix), buf[:n]...), from)
			}
		}()
		return pc.LocalAddr().String()
	}
	first, second := echo("a:"), echo("b:")
	udpPort := freePort(t, "udp")
	if err := p.engine.Replace(rules(DefaultDeny, fmt.Sprintf("udp :%d s %s", udpPort, first))); err != nil {
		t.Fatal(err)
	}
	u, err := net.Dial("udp4", fmt.Sprintf("127.0.0.1:%d", udpPort))
	if err != nil {
		t.Fatal(err)
	}
	defer u.Close()
	buf := make([]byte, 100)
	ask := func(want string) {
		t.Helper()
		u.SetDeadline(time.Now().Add(2 * time.Second))
		u.Write([]byte("hi"))
		n, err := u.Read(buf)
		if err != nil || string(buf[:n]) != want {
			t.Fatalf("got %q, %v; want %q", buf[:n], err, want)
		}
	}
	ask("a:hi")
	if err := p.engine.Replace(rules(DefaultDeny, fmt.Sprintf("udp :%d s %s", udpPort, second))); err != nil {
		t.Fatal(err)
	}
	ask("b:hi")
}

func TestIngressHasOwnSlots(t *testing.T) {
	p := listenerProxy(t)
	p.slots = make(chan struct{}, 1)
	p.ingressSlots = make(chan struct{}, 1)
	p.slots <- struct{}{} // outbound saturated
	defer func() { <-p.slots }()

	tcpTo := tcpEcho(t)
	tcpPort := freePort(t, "tcp")
	if err := p.engine.Replace(rules(DefaultDeny, fmt.Sprintf("ingress tcp :%d web %s", tcpPort, tcpTo))); err != nil {
		t.Fatal(err)
	}
	c, err := net.DialTimeout("tcp4", fmt.Sprintf("127.0.0.1:%d", tcpPort), time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	c.SetDeadline(time.Now().Add(time.Second))
	c.Write([]byte("ok"))
	c.(*net.TCPConn).CloseWrite()
	got, err := io.ReadAll(c)
	if err != nil || string(got) != "hi:ok" {
		t.Fatalf("ingress blocked by outbound slots: %q, %v", got, err)
	}
}

func TestUDPSessionCapDialFailureAndIdleExpiry(t *testing.T) {
	p := listenerProxy(t)
	p.udpIdle = 80 * time.Millisecond
	p.maxUDPSessions = 1

	pc, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pc.Close() })
	go func() {
		buf := make([]byte, 1500)
		for {
			n, from, err := pc.ReadFrom(buf)
			if err != nil {
				return
			}
			pc.WriteTo(append([]byte("ok:"), buf[:n]...), from)
		}
	}()

	var dials atomic.Int32
	baseDial := p.dial
	p.dial = func(ctx context.Context, network, addr string) (net.Conn, error) {
		if dials.Add(1) == 1 {
			return nil, errors.New("transient dial failure")
		}
		return baseDial(ctx, network, addr)
	}

	udpPort := freePort(t, "udp")
	if err := p.engine.Replace(rules(DefaultDeny, fmt.Sprintf("udp :%d s %s", udpPort, pc.LocalAddr().String()))); err != nil {
		t.Fatal(err)
	}

	u1, err := net.Dial("udp4", fmt.Sprintf("127.0.0.1:%d", udpPort))
	if err != nil {
		t.Fatal(err)
	}
	defer u1.Close()
	buf := make([]byte, 100)

	// First packet triggers a dial error; dialing[key] must be cleared so a retry succeeds.
	u1.Write([]byte("first"))
	u1.SetReadDeadline(time.Now().Add(80 * time.Millisecond))
	if _, err := u1.Read(buf); err == nil {
		t.Fatal("expected first packet to fail dial")
	}
	u1.SetReadDeadline(time.Now().Add(time.Second))
	u1.Write([]byte("second"))
	n, err := u1.Read(buf)
	if err != nil || string(buf[:n]) != "ok:second" {
		t.Fatalf("retry after dial error: got %q, %v", buf[:n], err)
	}

	// Second client is dropped while maxUDPSessions=1 is occupied.
	u2, err := net.Dial("udp4", fmt.Sprintf("127.0.0.1:%d", udpPort))
	if err != nil {
		t.Fatal(err)
	}
	defer u2.Close()
	u2.Write([]byte("capped"))
	u2.SetReadDeadline(time.Now().Add(40 * time.Millisecond))
	if _, err := u2.Read(buf); err == nil {
		t.Fatal("expected second client to be dropped at maxUDPSessions=1")
	}

	// After udpIdle elapses, u1's session expires and u2 can claim the slot.
	time.Sleep(120 * time.Millisecond)
	u2.SetReadDeadline(time.Now().Add(time.Second))
	u2.Write([]byte("after-idle"))
	n, err = u2.Read(buf)
	if err != nil || string(buf[:n]) != "ok:after-idle" {
		t.Fatalf("after idle expiry: got %q, %v", buf[:n], err)
	}
	if dials.Load() < 3 {
		t.Fatalf("expected fresh dial after idle expiry, got %d dials", dials.Load())
	}
}
