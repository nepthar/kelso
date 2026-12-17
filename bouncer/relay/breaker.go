package relay

import (
	"net"
	"sync"
	"time"
)

// The relay closes to new visitors for breakerCloses once it has turned away
// breakerTrips in breakerWindow for want of room. Only a full relay counts, so
// one address, held to -max-conns-per-address, cannot close it to the rest.
// Tests shorten these.
var (
	breakerTrips  = 100
	breakerWindow = 10 * time.Second
	breakerCloses = 5 * time.Minute
)

type breaker struct {
	mu    sync.Mutex
	start time.Time
	full  int
	until time.Time
}

func (b *breaker) closedUntil() time.Time {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.until
}

// turnedAway counts a visitor there was no room for, and is whether that one
// closed the relay.
func (b *breaker) turnedAway(now time.Time) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	if now.Sub(b.start) >= breakerWindow {
		b.start, b.full = now, 0
	}
	b.full++
	if b.full < breakerTrips {
		return false
	}
	b.start, b.full = time.Time{}, 0
	b.until = now.Add(breakerCloses)
	return true
}

// closedTo closes c at once while the breaker is open. Resetting it leaves
// nothing behind in the kernel, which a flood would fill.
func (r *Relay) closedTo(c net.Conn) bool {
	if !time.Now().Before(r.breaker.closedUntil()) {
		return false
	}
	r.stats.refused.Add(1)
	if tc, ok := c.(*net.TCPConn); ok {
		_ = tc.SetLinger(0)
	}
	_ = c.Close()
	return true
}
