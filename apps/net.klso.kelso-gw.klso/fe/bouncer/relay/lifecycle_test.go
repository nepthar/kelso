package relay

import (
	"bytes"
	"crypto/tls"
	"io"
	"net"
	"os"
	"testing"
	"time"

	"github.com/nepthar/kelso/bouncer/tunnel"
)

const site = "example.com"

func echoHome(t *testing.T, c *tunnel.Client) {
	server, _ := certificates(t)
	go func() {
		for {
			v, err := c.Accept()
			if err != nil {
				return
			}
			go func() {
				defer v.Close()
				conn := tls.Server(v, server)
				io.Copy(conn, conn)
			}()
		}
	}()
}

func connectVisitor(addr string, config *tls.Config, source net.IP) (*tls.Conn, error) {
	d := net.Dialer{Timeout: 8 * time.Second, LocalAddr: &net.TCPAddr{IP: source}}
	return tls.DialWithDialer(&d, "tcp", addr, config)
}

func exchange(v *tls.Conn, data []byte) error {
	v.SetDeadline(time.Now().Add(8 * time.Second))
	if _, err := v.Write(data); err != nil {
		return err
	}
	got := make([]byte, len(data))
	if _, err := io.ReadFull(v, got); err != nil {
		return err
	}
	if !bytes.Equal(data, got) {
		return io.ErrUnexpectedEOF
	}
	return nil
}

func expectClosed(t *testing.T, v *tls.Conn) {
	t.Helper()
	v.SetReadDeadline(time.Now().Add(2 * time.Second))
	if n, err := v.Read(make([]byte, 1)); n != 0 || err == nil || os.IsTimeout(err) {
		t.Fatalf("expected close, got %d bytes and %v", n, err)
	}
}

func active(r *Relay) int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.active
}

func TestFullRelay(t *testing.T) {
	t.Parallel()
	const slots = 32
	r, _ := start(t, local, key, slots)
	state := tunnel.State{Names: []string{site, "other.example.com"}}
	c := home(t, r.QUICAddr(), state)
	echoHome(t, c)
	_, config := certificates(t)
	open := func(name string) *tls.Conn {
		cfg := config.Clone()
		cfg.ServerName = name
		v, err := connectVisitor(r.TLSAddr(), cfg, nil)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { v.Close() })
		return v
	}
	vs := make([]*tls.Conn, slots)
	for i := range vs {
		vs[i] = open(site)
	}
	for i := range 4 {
		if v, err := connectVisitor(r.TLSAddr(), config, nil); err == nil {
			v.Close()
			t.Fatal("admitted a 33rd visitor")
		}
		vs[i].Close()
		wait(t, func() bool { return active(r) == slots-1 })
		vs[i] = open(site)
	}
	for i, v := range vs {
		if err := exchange(v, []byte("still here")); err != nil {
			t.Fatal(i, err)
		}
	}

	// Block while full, then remove the block without reconnecting.
	if err := c.Set(tunnel.State{Names: state.Names, Filters: []tunnel.Filter{{ID: "lock", Names: []string{site}}}}); err != nil {
		t.Fatal(err)
	}
	expectClosed(t, vs[0])
	wait(t, func() bool { return active(r) == 0 })
	other := open("other.example.com")
	if err := c.Set(tunnel.State{Names: []string{site}}); err != nil {
		t.Fatal(err)
	}
	wait(t, func() bool { return !r.HasRoute("other.example.com") && c.Status().Dropped["lock"] == slots })
	if n := c.Status().Closed["full"]; n != 4 {
		t.Fatalf("counted %d refusals, want 4", n)
	}
	expectClosed(t, other)
	for i := range vs {
		vs[i] = open(site)
	}
	c.Close()
	wait(t, func() bool { return active(r) == 0 && !r.HasRoute(site) })
	for _, v := range vs {
		expectClosed(t, v)
	}
	replacement := home(t, r.QUICAddr(), state)
	echoHome(t, replacement)
	if err := exchange(open(site), []byte("back")); err != nil {
		t.Fatal(err)
	}
}
