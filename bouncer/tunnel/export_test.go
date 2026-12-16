package tunnel

import (
	"testing"
	"time"
)

// SetCAARecheck shortens the CAA recheck intervals, for refused names and for
// passed ones, until the test ends. Call it before starting a client.
func SetCAARecheck(t *testing.T, d time.Duration) {
	refused, passed := caaRecheck, caaPassed
	caaRecheck, caaPassed = d, d
	t.Cleanup(func() { caaRecheck, caaPassed = refused, passed })
}
