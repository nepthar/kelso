package tunnel

import (
	"context"
	"io"
	"net"
	"testing"
	"testing/synctest"
	"time"
)

type pausedWrite struct {
	started chan struct{}
	written bool
}

func (p *pausedWrite) Writing(ctx context.Context, _ bool, _ int) {
	close(p.started)
	select {
	case <-ctx.Done():
	case <-time.After(12 * time.Second):
	}
}

func (p *pausedWrite) Written(bool, int) { p.written = true }

func TestPipeStopsPacedWrite(t *testing.T) {
	for _, reason := range []string{"disconnect", "cancel"} {
		t.Run(reason, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ctx, cancel := context.WithCancel(t.Context())
				defer cancel()
				a, client := net.Pipe()
				defer client.Close()
				b, home := net.Pipe()
				defer home.Close()
				observer := &pausedWrite{started: make(chan struct{})}
				done := make(chan struct{})
				go func() { Pipe(ctx, a, b, observer); close(done) }()
				go client.Write([]byte("request"))
				<-observer.started
				start := time.Now()
				if reason == "disconnect" {
					home.Close()
				} else {
					cancel()
				}
				<-done
				if elapsed := time.Since(start); elapsed != 0 || observer.written {
					t.Fatalf("pipe returned after %v, attempted write: %v", elapsed, observer.written)
				}
			})
		})
	}
}

type halfClosed struct{ net.Conn }

func (halfClosed) Read([]byte) (int, error) { return 0, io.EOF }

type replyConn struct {
	net.Conn
	ready chan struct{}
}

func (c replyConn) CloseWrite() error { close(c.ready); return nil }

func TestPipeDrainsReplyAfterEOF(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		a, client := net.Pipe()
		defer client.Close()
		b, home := net.Pipe()
		defer home.Close()
		ready := make(chan struct{})
		go Pipe(t.Context(), halfClosed{a}, replyConn{b, ready}, nil)
		<-ready
		go func() { home.Write([]byte("reply")); home.Close() }()
		if got, err := io.ReadAll(client); err != nil || string(got) != "reply" {
			t.Fatalf("reply %q: %v", got, err)
		}
	})
}
