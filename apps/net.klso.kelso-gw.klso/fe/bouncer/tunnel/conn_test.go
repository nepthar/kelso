package tunnel

import (
	"io"
	"net"
	"testing"
	"testing/synctest"
)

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
