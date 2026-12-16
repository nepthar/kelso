package tunnel

import (
	"context"
	"io"
	"net"
	"sync"
	"sync/atomic"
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

// Pipe copies between a and b until both directions finish, ctx ends, or
// neither side sends anything for idle (0: no limit). It closes both and
// returns the bytes copied each way. count, if set, sees every chunk.
func Pipe(ctx context.Context, a, b net.Conn, idle time.Duration, count func(aToB bool, n int)) (aToB, bToA int64) {
	defer a.Close()
	defer b.Close()

	var lastActive atomic.Int64
	touch := func() { lastActive.Store(time.Now().UnixNano()) }
	touch()

	stop := make(chan struct{})
	defer close(stop)
	go func() {
		var tick <-chan time.Time
		if idle > 0 {
			t := time.NewTicker(min(idle/4+time.Millisecond, time.Second))
			defer t.Stop()
			tick = t.C
		}
		for {
			select {
			case <-stop:
				return
			case <-ctx.Done():
			case <-tick:
				if time.Since(time.Unix(0, lastActive.Load())) < idle {
					continue
				}
			}
			_ = a.Close()
			_ = b.Close()
			return
		}
	}()

	var wg sync.WaitGroup
	wg.Add(2)
	half := func(dst, src net.Conn, forward bool, total *int64) {
		defer wg.Done()
		buf := make([]byte, 32*1024)
		for {
			n, err := src.Read(buf)
			if n > 0 {
				touch()
				if idle > 0 {
					_ = dst.SetWriteDeadline(time.Now().Add(idle))
				}
				w, werr := dst.Write(buf[:n])
				if idle > 0 {
					_ = dst.SetWriteDeadline(time.Time{})
				}
				*total += int64(w)
				if count != nil && w > 0 {
					count(forward, w)
				}
				touch()
				if werr != nil {
					err = werr
				}
			}
			if err != nil {
				// Ending only our own half keeps a reply in flight the other way.
				if cw, ok := dst.(interface{ CloseWrite() error }); ok && err == io.EOF {
					_ = cw.CloseWrite()
				} else {
					_ = dst.Close()
					_ = src.Close()
				}
				return
			}
		}
	}
	go half(b, a, true, &aToB)
	go half(a, b, false, &bToA)
	wg.Wait()
	return aToB, bToA
}
