package testkit

import (
	"log"
	"strings"
	"sync"
	"testing"
)

// Logger writes to t.Log until the test ends, and keeps every line for
// Contains. Goroutines that outlive the test log nowhere instead of panicking.
func Logger(t testing.TB, prefix string) (*log.Logger, *Lines) {
	l := &Lines{t: t}
	t.Cleanup(func() {
		l.mu.Lock()
		l.done = true
		l.mu.Unlock()
	})
	return log.New(l, prefix, 0), l
}

type Lines struct {
	t    testing.TB
	mu   sync.Mutex
	done bool
	all  strings.Builder
}

func (l *Lines) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.all.Write(p)
	if !l.done {
		l.t.Log(strings.TrimRight(string(p), "\n"))
	}
	return len(p), nil
}

func (l *Lines) Contains(s string) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	return strings.Contains(l.all.String(), s)
}

func (l *Lines) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.all.String()
}
