package tunnel

import (
	"bytes"
	"context"
	"errors"
	"log"
	"net"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/quic-go/quic-go"
)

func TestRetry(t *testing.T) {
	dns := &net.DNSError{Err: "timeout", Name: "relay.example.com", IsTimeout: true}
	if _, msg := retry(dns, 0); msg != dns.Error() {
		t.Fatal(msg)
	}
	for _, err := range []error{&quic.IdleTimeoutError{}, &quic.HandshakeTimeoutError{}} {
		if _, msg := retry(err, 0); !strings.Contains(msg, "UDP") {
			t.Fatal(msg)
		}
	}
	for _, tc := range []struct {
		code           quic.ApplicationErrorCode
		previous, want time.Duration
		message        string
	}{
		{0, 0, time.Second, ""},
		{0, 16 * time.Second, 30 * time.Second, ""},
		{KeyRefused, time.Second, 2 * time.Second, "key"},
		{TakenOver, 0, 5 * time.Minute, "took over"},
		{0, 5 * time.Minute, time.Second, ""},
		{InvalidState, 0, time.Second, "bad filter"},
	} {
		wait, msg := retry(&quic.ApplicationError{ErrorCode: tc.code, ErrorMessage: "bad filter"}, tc.previous)
		if wait != tc.want || !strings.Contains(msg, tc.message) {
			t.Error(tc, wait, msg)
		}
	}
	if _, msg := retry(&quic.ApplicationError{Remote: true}, 0); !strings.Contains(msg, "may be restarting") {
		t.Error(msg)
	}
	if _, msg := retry(&quic.ApplicationError{Remote: true, ErrorMessage: "going away"}, 0); msg != "going away" {
		t.Error(msg)
	}
}

func TestStartIsClosedUntilSet(t *testing.T) {
	c, err := Start(t.Context(), Config{Relay: "192.0.2.1:43010", Key: strings.Repeat("a", 32), dialAddr: func(ctx context.Context, name string) (*quic.Conn, error) {
		<-ctx.Done()
		return nil, ctx.Err()
	}})
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if s := c.state.Load(); s.Validate() != nil || !s.Close {
		t.Fatal("the State sent before the first Set must be valid and closed")
	}
}

func TestSetDuringOutage(t *testing.T) {
	for _, addr := range []string{"bad", "x:bad", "x:65536", "x:0", ":123"} {
		if CheckAddress(addr, "") == nil {
			t.Error(addr)
		}
	}
	synctest.Test(t, func(t *testing.T) {
		var logs bytes.Buffer
		hold := make(chan struct{})
		calls := 0
		c, err := Start(t.Context(), Config{Relay: "192.0.2.1:43010", Key: strings.Repeat("a", 32), IPv6: "2001:db8::1", Logger: log.New(&logs, "", 0), dialAddr: func(ctx context.Context, name string) (*quic.Conn, error) {
			calls++
			if name != []string{"192.0.2.1:43010", "[2001:db8::1]:43010"}[(calls-1)%2] {
				t.Error(name)
			}
			<-hold
			if calls%2 == 1 {
				return nil, &quic.HandshakeTimeoutError{}
			}
			return nil, errors.New("offline")
		}})
		if err != nil {
			t.Fatal(err)
		}
		defer c.Close()
		synctest.Wait()
		for _, s := range []State{{Names: []string{"x"}}, {Filters: []Filter{{ID: "stop"}}}, {}} {
			s.Limit = 1
			if err := c.Set(s); err != nil {
				t.Fatal(err)
			}
		}
		close(hold)
		time.Sleep(4 * time.Second)
		synctest.Wait()
		if calls != 6 || !strings.Contains(c.Status().Error, "UDP") || logs.String() != c.Status().Error+"\n" {
			t.Fatal(calls, c.Status(), logs.String())
		}
	})
}
