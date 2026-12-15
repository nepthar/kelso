package tunnel

import (
	"testing"
	"time"
)

// SetCAARecheck shortens the CAA recheck interval until the test ends. Call it
// before starting a client.
func SetCAARecheck(t *testing.T, d time.Duration) {
	old := caaRecheck
	caaRecheck = d
	t.Cleanup(func() { caaRecheck = old })
}
