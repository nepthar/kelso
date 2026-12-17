package relay

import (
	"testing"
	"time"
)

func TestBreaker(t *testing.T) {
	var b breaker
	now := time.Now()
	turnAway := func(n int) (tripped bool) {
		for range n {
			tripped = b.turnedAway(now)
		}
		return tripped
	}
	if turnAway(breakerTrips-1) || !b.closedUntil().IsZero() {
		t.Fatal("tripped early")
	}
	now = now.Add(breakerWindow)
	if turnAway(breakerTrips - 1) {
		t.Fatal("counted across windows")
	}
	if !turnAway(1) || !b.closedUntil().Equal(now.Add(breakerCloses)) {
		t.Fatalf("closed until %v", b.closedUntil())
	}
	now = now.Add(breakerCloses)
	if turnAway(breakerTrips - 1) {
		t.Fatal("what tripped it counted again")
	}
}
