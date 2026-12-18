package relay

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/nepthar/kelso/bouncer/tunnel"
	"github.com/quic-go/quic-go"
)

const key = "loopback-test-only-0123456789abcdef"
const local = "127.0.0.1:0"

func start(t *testing.T, addr, secret string, slots int) (*Relay, func()) {
	r, err := New(Config{TLSAddr: local, HTTPAddr: local, QUICAddr: addr, Key: secret, Slots: slots})
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	ctx, stop := context.WithCancel(t.Context())
	go func() { done <- r.Run(ctx); close(done) }()
	shutdown := func() {
		stop()
		if err := <-done; err != nil {
			t.Error(err)
		}
	}
	t.Cleanup(shutdown)
	return r, shutdown
}

func wait(t *testing.T, ok func() bool) {
	t.Helper()
	until := time.Now().Add(12 * time.Second)
	for !ok() {
		if time.Now().After(until) {
			t.Fatal("timed out")
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func home(t *testing.T, addr string, s tunnel.State) *tunnel.Client {
	t.Helper()
	c, err := tunnel.Start(t.Context(), tunnel.Config{Relay: addr, Key: key})
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Set(s); err != nil {
		t.Fatal(err)
	}
	wait(t, func() bool { return !c.Status().Since.IsZero() })
	return c
}

func certificates(t *testing.T) (server, client *tls.Config) {
	h := httptest.NewTLSServer(nil)
	defer h.Close()
	roots := x509.NewCertPool()
	roots.AddCert(h.Certificate())
	return h.TLS, &tls.Config{RootCAs: roots, ServerName: "example.com"}
}

func TestPublication(t *testing.T) {
	t.Parallel()
	r, _ := start(t, local, key, DefaultSlots)
	check := func(code int) {
		req, _ := http.NewRequest("GET", "http://"+r.HTTPAddr()+"/a?q=1", nil)
		req.Host = "example.com:80"
		resp, err := http.DefaultTransport.RoundTrip(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		if resp.StatusCode != code || code == 308 && resp.Header.Get("Location") != "https://example.com/a?q=1" {
			t.Fatal(resp)
		}
	}
	check(404)
	c := home(t, r.QUICAddr(), tunnel.State{})
	if c.Status().Closed["unknown-name"] != 1 {
		t.Fatal(c.Status())
	}
	check(404)
	server, client := certificates(t)
	if v, err := tls.Dial("tcp", r.TLSAddr(), client); err == nil {
		v.Close()
		t.Fatal("empty state served a visitor")
	}
	s := tunnel.State{Names: []string{"example.com"}}
	if err := c.Set(s); err != nil {
		t.Fatal(err)
	}
	wait(t, func() bool { return r.HasRoute("example.com") })
	check(308)
	accepted := make(chan net.Addr, 1)
	go func() {
		v, err := c.Accept()
		if err != nil {
			return
		}
		defer v.Close()
		accepted <- v.RemoteAddr()
		conn := tls.Server(v, server)
		io.Copy(conn, conn)
	}()
	v, err := tls.Dial("tcp", r.TLSAddr(), client)
	if err != nil {
		t.Fatal(err)
	}
	defer v.Close()
	if from := <-accepted; from.String() != v.LocalAddr().String() {
		t.Fatal(from)
	}
	for _, data := range [][]byte{make([]byte, 32), bytes.Repeat([]byte("{"), 1<<20), nil} {
		q, err := quic.DialAddr(t.Context(), r.QUICAddr(), &tls.Config{InsecureSkipVerify: true, NextProtos: []string{tunnel.ALPN}}, nil)
		if err != nil {
			t.Fatal(err)
		}
		ctrl, _ := q.OpenStream()
		ctrl.SetDeadline(time.Now().Add(12 * time.Second))
		if data != nil {
			ctrl.Write(data)
		}
		var app *quic.ApplicationError
		if n, err := ctrl.Read(make([]byte, 32)); n != 0 || !errors.As(err, &app) || app.ErrorCode != tunnel.KeyRefused {
			t.Fatalf("stranger got %d bytes, %v", n, err)
		}
		v.SetDeadline(time.Now().Add(2 * time.Second))
		v.Write([]byte("ok"))
		b := make([]byte, 2)
		if _, err := io.ReadFull(v, b); err != nil || string(b) != "ok" {
			t.Fatal("stranger disturbed home", err)
		}
	}
	s.Filters = []tunnel.Filter{{ID: "block"}}
	v.SetDeadline(time.Now().Add(2 * time.Second))
	if err := c.Set(s); err != nil {
		t.Fatal(err)
	}
	if _, err := v.Read(make([]byte, 1)); err == nil || os.IsTimeout(err) {
		t.Fatal("filter did not end visitor", err)
	}
	wait(t, func() bool { return c.Status().Dropped["block"] == 1 })
	if c.Status().Closed["unknown-name"] != 3 {
		t.Fatal(c.Status())
	}
	other := home(t, r.QUICAddr(), tunnel.State{})
	wait(t, func() bool { return strings.Contains(c.Status().Error, "took over") })
	if r.HasRoute("example.com") || other.Status().Slots != 256 {
		t.Fatal("old state survived takeover")
	}
}

func TestControl(t *testing.T) {
	for _, state := range []string{"{\"names\":[\"*.invalid\"]}\n", "{\"revision\":1}\n", ""} {
		t.Run(state, func(t *testing.T) {
			t.Parallel()
			r, _ := start(t, local, key, DefaultSlots)
			q, err := quic.DialAddr(t.Context(), r.QUICAddr(), &tls.Config{InsecureSkipVerify: true, NextProtos: []string{tunnel.ALPN}}, nil)
			if err != nil {
				t.Fatal(err)
			}
			defer q.CloseWithError(0, "")
			ctrl, err := q.OpenStream()
			if err != nil {
				t.Fatal(err)
			}
			ctrl.SetDeadline(time.Now().Add(12 * time.Second))
			if err := tunnel.Authenticate(q, ctrl, key, tunnel.HomeSide); err != nil {
				t.Fatal(err)
			}
			if state != "" {
				io.WriteString(ctrl, state)
			}
			var app *quic.ApplicationError
			if _, err := ctrl.Read(make([]byte, 1)); !errors.As(err, &app) || app.ErrorCode != tunnel.InvalidState || app.ErrorMessage == "" {
				t.Fatal(err)
			}
		})
	}
}
