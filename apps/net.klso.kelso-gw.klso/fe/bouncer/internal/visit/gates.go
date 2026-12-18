// Package visit decides admission and eviction from values alone.
package visit

import (
	"net/netip"
	"slices"
	"time"

	"github.com/nepthar/kelso/bouncer/tunnel"
)

type Reason struct{ Closed, Filter string }

var (
	AddressLimit = Reason{Closed: "address-limit"}
	Busy         = Reason{Closed: "busy"}
	NoHostname   = Reason{Closed: "no-hostname"}
	NoHome       = Reason{Closed: "no-home"}
	Unknown      = Reason{Closed: "unknown-name"}
	Full         = Reason{Closed: "full"}
	Stalled      = Reason{Closed: "stalled"}
	Shut         = Reason{Closed: "closed-by-home"}
)

type Usage struct{ Open, Pending, AllPending int }

func Address(ip netip.Addr) netip.Prefix {
	ip = ip.Unmap()
	if ip.Is6() {
		return netip.PrefixFrom(ip, 64).Masked()
	}
	return netip.PrefixFrom(ip, 32)
}

func Add(u Usage) Reason {
	if u.Open >= 48 || u.Pending >= 16 {
		return AddressLimit
	}
	if u.AllPending >= 256 {
		return Busy
	}
	return Reason{}
}

type Visitor struct {
	IP   netip.Addr
	Name string
}

func (v Visitor) blocked(filters []tunnel.Filter) Reason {
	for _, f := range filters {
		if len(f.Names) > 0 && !slices.Contains(f.Names, v.Name) {
			continue
		}
		if len(f.CIDRs) == 0 || slices.ContainsFunc(f.CIDRs, func(p netip.Prefix) bool { return p.Contains(v.IP) }) {
			return Reason{Filter: f.ID}
		}
	}
	return Reason{}
}

// Limit is how many visitors may be active: what home asked for, at most
// the relay's slots, and none until home has said.
func Limit(s *tunnel.State, slots int) int {
	if s == nil {
		return 0
	}
	return min(s.Admission.Max(), slots)
}

func Route(v Visitor, s *tunnel.State, full bool) Reason {
	if s == nil {
		return NoHome
	}
	if !slices.Contains(s.Names, v.Name) {
		return Unknown
	}
	if s.Admission.Closed() {
		return Shut
	}
	if why := v.blocked(s.Filters); why.Filter != "" {
		return why
	}
	if full {
		return Full
	}
	return Reason{}
}

func ToClose(v Visitor, s tunnel.State, idle time.Duration) Reason {
	if s.Admission.Closed() {
		return Shut
	}
	if why := v.blocked(s.Filters); why.Filter != "" {
		return why
	}
	if !slices.Contains(s.Names, v.Name) {
		return Unknown
	}
	if idle >= 2*time.Minute {
		return Stalled
	}
	return Reason{}
}
