package visit

import (
	"net/netip"
	"testing"
	"time"

	"github.com/nepthar/kelso/bouncer/tunnel"
)

func TestGates(t *testing.T) {
	for _, tc := range []struct {
		u    Usage
		want Reason
	}{
		{Usage{47, 15, 255}, Reason{}},
		{Usage{48, 0, 0}, AddressLimit},
		{Usage{16, 16, 256}, AddressLimit},
		{Usage{0, 0, 256}, Busy},
	} {
		if got := Add(tc.u); got != tc.want {
			t.Errorf("add %+v: %v", tc.u, got)
		}
	}
	ip := netip.MustParseAddr("2001:db8::1")
	if Address(ip) != Address(ip.Next()) || Address(netip.MustParseAddr("::ffff:127.0.0.1")) != Address(netip.MustParseAddr("127.0.0.1")) {
		t.Fatal("address groups")
	}
	f := tunnel.Filter{ID: "deny", CIDRs: []netip.Prefix{Address(ip)}, Names: []string{"x"}}
	published := &tunnel.State{Names: []string{"x"}}
	blocked := &tunnel.State{Names: published.Names, Filters: []tunnel.Filter{f}}
	unrelated := &tunnel.State{Names: published.Names, Filters: []tunnel.Filter{
		{ID: "other-name", Names: []string{"y"}},
		{ID: "other-address", CIDRs: []netip.Prefix{netip.MustParsePrefix("192.0.2.0/24")}},
	}}
	withdrawn := &tunnel.State{Filters: blocked.Filters}
	v := Visitor{ip, "x"}
	drop := Reason{Filter: "deny"}
	for _, tc := range []struct {
		s    *tunnel.State
		full bool
		want Reason
	}{
		{nil, true, NoHome},
		{withdrawn, true, Unknown},
		{blocked, true, drop},
		{published, true, Full},
		{published, false, Reason{}},
		{unrelated, false, Reason{}},
	} {
		if got := Route(v, tc.s, tc.full); got != tc.want {
			t.Errorf("route %+v: %v", tc, got)
		}
	}
	for _, tc := range []struct {
		s    *tunnel.State
		idle time.Duration
		want Reason
	}{
		{withdrawn, 2 * time.Minute, drop},
		{&tunnel.State{}, 2 * time.Minute, Unknown},
		{published, 2 * time.Minute, Stalled},
		{published, 2*time.Minute - 1, Reason{}},
	} {
		if got := ToClose(v, *tc.s, tc.idle); got != tc.want {
			t.Errorf("toClose %+v: %v", tc, got)
		}
	}
}
