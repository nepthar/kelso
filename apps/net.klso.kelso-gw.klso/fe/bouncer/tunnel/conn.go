package tunnel

import (
	"context"
	"io"
	"net"
	"sync"
	"time"

	"github.com/quic-go/quic-go"
)

// StreamConn presents a QUIC stream as a net.Conn with the given addresses.
// CloseWrite ends the sending side only.
type StreamConn struct {
	stream        *quic.Stream
	local, remote net.Addr
	onClose       func()
	closeOnce     sync.Once
	writing       sync.Mutex
}

func NewStreamConn(s *quic.Stream, local, remote net.Addr) *StreamConn {
	return &StreamConn{stream: s, local: local, remote: remote}
}

func (c *StreamConn) Read(p []byte) (int, error) { return c.stream.Read(p) }
func (c *StreamConn) Write(p []byte) (int, error) {
	c.writing.Lock()
	defer c.writing.Unlock()
	return c.stream.Write(p)
}
func (c *StreamConn) CloseWrite() error { return c.stream.Close() }

// Close still delivers what was written, as closing a TCP connection does. It
// cuts off a Write in progress, which may be waiting on a peer that stopped
// reading.
func (c *StreamConn) Close() error {
	c.closeOnce.Do(func() {
		c.stream.CancelRead(0)
		if c.writing.TryLock() {
			_ = c.stream.Close()
			c.writing.Unlock()
		} else {
			c.stream.CancelWrite(0)
		}
		if c.onClose != nil {
			c.onClose()
		}
	})
	return nil
}
func (c *StreamConn) LocalAddr() net.Addr                { return c.local }
func (c *StreamConn) RemoteAddr() net.Addr               { return c.remote }
func (c *StreamConn) SetDeadline(t time.Time) error      { return c.stream.SetDeadline(t) }
func (c *StreamConn) SetReadDeadline(t time.Time) error  { return c.stream.SetReadDeadline(t) }
func (c *StreamConn) SetWriteDeadline(t time.Time) error { return c.stream.SetWriteDeadline(t) }

// PipeObserver sees the start and completion of each write, including partial writes.
type PipeObserver interface {
	Writing(ctx context.Context, aToB bool, n int)
	Written(aToB bool, n int)
}

// Pipe copies until both directions finish or ctx ends.
// EOF still allows a reply in the other direction.
func Pipe(parent context.Context, a, b net.Conn, observer PipeObserver) {
	ctx, cancel := context.WithCancel(parent)
	closeBoth := func() { cancel(); _ = a.Close(); _ = b.Close() }
	defer closeBoth()
	stop := context.AfterFunc(parent, closeBoth)
	defer stop()

	var wg sync.WaitGroup
	half := func(dst, src net.Conn, forward bool) {
		buf := make([]byte, 32*1024)
		for {
			n, err := src.Read(buf)
			if n > 0 {
				if observer != nil {
					observer.Writing(ctx, forward, n)
				}
				if ctx.Err() != nil {
					return
				}
				w, werr := dst.Write(buf[:n])
				if observer != nil {
					observer.Written(forward, w)
				}
				if werr != nil {
					err = werr
				}
			}
			if err != nil {
				if cw, ok := dst.(interface{ CloseWrite() error }); ok && err == io.EOF {
					_ = cw.CloseWrite()
				} else {
					closeBoth()
				}
				return
			}
		}
	}
	wg.Go(func() { half(b, a, true) })
	half(a, b, false)
	wg.Wait()
}
