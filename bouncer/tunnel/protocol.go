package tunnel

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/netip"

	"github.com/nepthar/kelso/bouncer/sni"
)

// ALPN identifies this wire protocol. After the QUIC handshake the home opens
// one bidirectional control stream. The two sides exchange key proofs on it
// (see Proof), then newline-delimited JSON: the home sends Registration
// messages and the relay answers with Reply messages. Every other stream is
// opened by the relay for one visitor and starts with a PROXY v2 header
// followed by the visitor's TLS bytes.
const ALPN = "bouncer/3"

// Limits on what one registration can make the relay hold.
const (
	MaxMessageSize = 64 << 10
	MaxNames       = 100
	MaxFilters     = 64
	MaxCIDRs       = 1024 // across all filters of a registration
	maxFilterID    = 64
	maxExpiresIn   = 100 * 365 * 24 * 3600 // prevents int64 time.Duration overflow
)

// Registration replaces a home's names and filters as a whole. Revision must
// grow with each message on a connection.
type Registration struct {
	Revision uint64   `json:"revision"`
	Names    []string `json:"names"`
	Filters  []Filter `json:"filters,omitempty"`
}

// Filter drops new and open visitor connections whose address is in CIDRs (empty: any)
// and whose server name matches Names (empty: any name of the registration).
// ExpiresIn is in seconds; 0 never expires.
type Filter struct {
	ID        string         `json:"id"`
	CIDRs     []netip.Prefix `json:"cidrs,omitempty"`
	Names     []string       `json:"names,omitempty"`
	ExpiresIn int64          `json:"expires_in,omitempty"`
}

// Reply types sent by the relay.
const (
	ReplyStatus   = "status"   // Revision was applied; Names has a state for each
	ReplyRefused  = "refused"  // Revision was invalid; the previous one stays active
	ReplyCounters = "counters" // Counters for this registration
	ReplyClosed   = "closed"   // the relay takes no new visitors, for any home, for ClosedFor
)

type Reply struct {
	Type     string      `json:"type"`
	Revision uint64      `json:"revision,omitempty"`
	Error    string      `json:"error,omitempty"`
	Names    []NameState `json:"names,omitempty"`
	Counters *Counters   `json:"counters,omitempty"`
	// ClosedFor is in seconds.
	ClosedFor int64 `json:"closed_for,omitempty"`
}

// Name states.
const (
	Pending  = "pending"  // sent, not yet answered
	Accepted = "accepted" // the relay forwards visitors for it here
	Refused  = "refused"  // Reason says why and how to fix it
	Taken    = "taken"    // a newer connection registered it
)

type NameState struct {
	Name   string `json:"name"`
	State  string `json:"state"`
	Reason string `json:"reason,omitempty"`
}

type Counters struct {
	Connections uint64            `json:"connections"`
	Active      int64             `json:"active"`
	BytesIn     uint64            `json:"bytes_in"`  // visitors to home
	BytesOut    uint64            `json:"bytes_out"` // home to visitors
	Filtered    map[string]uint64 `json:"filtered,omitempty"`
}

// Validate checks a registration's shape and limits, not whether the relay
// will accept its names.
func (r *Registration) Validate() error {
	if len(r.Names) > MaxNames {
		return fmt.Errorf("%d names is more than the limit of %d", len(r.Names), MaxNames)
	}
	if err := validNames(r.Names); err != nil {
		return err
	}
	if len(r.Filters) > MaxFilters {
		return fmt.Errorf("%d filters is more than the limit of %d", len(r.Filters), MaxFilters)
	}
	ids := map[string]bool{}
	cidrs := 0
	for _, f := range r.Filters {
		if f.ID == "" || len(f.ID) > maxFilterID {
			return fmt.Errorf("filter id %q must be 1 to %d characters", f.ID, maxFilterID)
		}
		if ids[f.ID] {
			return fmt.Errorf("filter id %q is used twice", f.ID)
		}
		ids[f.ID] = true
		if f.ExpiresIn < 0 {
			return fmt.Errorf("filter %q: expires_in must not be negative", f.ID)
		}
		if f.ExpiresIn > maxExpiresIn {
			return fmt.Errorf("filter %q: expires_in %d is over the limit of %d", f.ID, f.ExpiresIn, maxExpiresIn)
		}
		if len(f.Names) > MaxNames {
			return fmt.Errorf("filter %q: %d names is more than the limit of %d", f.ID, len(f.Names), MaxNames)
		}
		if err := validNames(f.Names); err != nil {
			return fmt.Errorf("filter %q: %w", f.ID, err)
		}
		for _, p := range f.CIDRs {
			if !p.IsValid() {
				return fmt.Errorf("filter %q has an invalid CIDR", f.ID)
			}
		}
		cidrs += len(f.CIDRs)
	}
	if cidrs > MaxCIDRs {
		return fmt.Errorf("%d CIDRs is more than the limit of %d", cidrs, MaxCIDRs)
	}
	return nil
}

func validNames(names []string) error {
	seen := map[string]bool{}
	for _, n := range names {
		if n != sni.Normalize(n) || !sni.ValidName(n) {
			return fmt.Errorf("%q is not a lowercase hostname or *.wildcard", n)
		}
		if seen[n] {
			return fmt.Errorf("%q is listed twice", n)
		}
		seen[n] = true
	}
	return nil
}

// WriteMessage sends v as one line of JSON.
func WriteMessage(w io.Writer, v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	if len(b) >= MaxMessageSize {
		return fmt.Errorf("message of %d bytes is over the %d byte limit", len(b), MaxMessageSize)
	}
	_, err = w.Write(append(b, '\n'))
	return err
}

// MessageReader reads newline-delimited JSON messages of at most
// MaxMessageSize bytes.
type MessageReader struct{ s *bufio.Scanner }

func NewMessageReader(r io.Reader) *MessageReader {
	s := bufio.NewScanner(r)
	s.Buffer(make([]byte, 0, 4096), MaxMessageSize)
	return &MessageReader{s}
}

// Read decodes the next message into v. A malformed message is an error the
// reader can continue past; io.EOF and oversized messages end the stream.
func (m *MessageReader) Read(v any) error {
	if !m.s.Scan() {
		if err := m.s.Err(); err != nil {
			if errors.Is(err, bufio.ErrTooLong) {
				return fmt.Errorf("message is over the %d byte limit", MaxMessageSize)
			}
			return err
		}
		return io.EOF
	}
	if err := json.Unmarshal(m.s.Bytes(), v); err != nil {
		return &MalformedError{err}
	}
	return nil
}

// MalformedError is a message that was not valid JSON for its type.
type MalformedError struct{ Err error }

func (e *MalformedError) Error() string { return "malformed message: " + e.Err.Error() }
