package tunnel

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/netip"
	"strings"
	"time"

	"github.com/quic-go/quic-go"
)

const (
	ALPN           = "bouncer/5"
	Version        = 2
	DefaultPort    = "43010"
	MaxSlots       = 1024
	TakenOver      = 3
	InvalidState   = 4
	StreamWait     = 5 * time.Second
	MaxMessageSize = 2 << 20
	MaxNames       = 100
	MaxFilters     = 64
	MaxCIDRs       = 1024 // across all filters of a State
	maxFilterID    = 64

	streamReceiveWindow  = 256 << 10
	connectionWindowUnit = 4 << 20
	// A silent cut is noticed after the idle timeout. Until then the relay
	// still sends visitors into the dead tunnel.
	tunnelIdleTimeout   = 15 * time.Second
	homeKeepAlivePeriod = 5 * time.Second
)

type State struct {
	Names   []string `json:"names"`
	Filters []Filter `json:"filters"`
	// Home decides in every State. A State without a decision is invalid.
	Admission *Admission `json:"admission"`
}

// Admission is Limit(n) or Close. Limit admits visitors while fewer than n
// are active and keeps the ones above a lowered n. Limit(0) drains. Close
// also ends the active ones.
type Admission struct {
	limit int
	close bool
}

func Limit(n int) *Admission { return &Admission{limit: n} }

func Close() *Admission { return &Admission{close: true} }

func (a *Admission) Closed() bool { return a != nil && a.close }

// Max is how many visitors may be active: zero when closed.
func (a *Admission) Max() int {
	if a == nil {
		return 0
	}
	return a.limit
}

func (a Admission) MarshalJSON() ([]byte, error) {
	if a.close {
		return []byte(`{"close":true}`), nil
	}
	return fmt.Appendf(nil, `{"limit":%d}`, a.limit), nil
}

// Exactly one of {"limit": n} and {"close": true}, so that nothing reads
// as open by default.
func (a *Admission) UnmarshalJSON(b []byte) error {
	var doc map[string]json.RawMessage
	if err := json.Unmarshal(b, &doc); err != nil || len(doc) != 1 {
		return errors.New(`admission must be {"limit": n} or {"close": true}`)
	}
	if raw, ok := doc["close"]; ok && string(raw) == "true" {
		*a = Admission{close: true}
		return nil
	}
	var n uint32
	if raw, ok := doc["limit"]; !ok || string(raw) == "null" || json.Unmarshal(raw, &n) != nil {
		return errors.New(`admission must be {"limit": n} or {"close": true}`)
	}
	// No relay has this many slots, and it keeps a 32-bit int positive.
	*a = Admission{limit: int(min(n, math.MaxInt32))}
	return nil
}

type Filter struct {
	ID    string         `json:"id"`
	CIDRs []netip.Prefix `json:"cidrs,omitempty"`
	Names []string       `json:"names,omitempty"`
}

type Report struct {
	Version  int               `json:"version"`
	Visitors int               `json:"visitors"`
	Slots    int               `json:"slots"`
	Limit    int               `json:"limit"` // what home asked for, at most Slots
	Closed   map[string]uint64 `json:"closed"`
	Dropped  map[string]uint64 `json:"dropped"`
}

func QUICConfig(slots int, home bool) *quic.Config {
	// quic-go grants another connection window after a quarter is read.
	usablePerUnit := connectionWindowUnit * 3 / 4
	units := (slots*streamReceiveWindow + usablePerUnit - 1) / usablePerUnit
	total := uint64(units) * connectionWindowUnit
	c := &quic.Config{
		MaxIncomingStreams:             1,
		MaxIncomingUniStreams:          -1,
		MaxIdleTimeout:                 tunnelIdleTimeout,
		InitialStreamReceiveWindow:     streamReceiveWindow,
		MaxStreamReceiveWindow:         streamReceiveWindow,
		InitialConnectionReceiveWindow: total,
		MaxConnectionReceiveWindow:     total,
	}
	if home {
		c.KeepAlivePeriod = homeKeepAlivePeriod
		c.MaxIncomingStreams = MaxSlots
	}
	return c
}

func (r State) Validate() error {
	if r.Admission == nil || r.Admission.limit < 0 {
		return errors.New(`a State needs an admission of {"limit": n} or {"close": true}`)
	}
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
		if n != strings.ToLower(n) || !ValidHostname(n) {
			return fmt.Errorf("%q is not a lowercase hostname", n)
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

	line := bytes.TrimSpace(m.s.Bytes())
	if len(line) == 0 || line[0] != '{' || !json.Valid(line) {
		return errors.New("expected one JSON object")
	}
	d := json.NewDecoder(bytes.NewReader(line))
	d.DisallowUnknownFields()
	return d.Decode(v)
}

func WriteAddress(w io.Writer, a netip.AddrPort) error {
	ip := a.Addr().Unmap()
	kind := byte(4)
	if ip.Is6() {
		kind = 6
	}
	b := append([]byte{kind}, ip.AsSlice()...)
	_, err := w.Write(binary.BigEndian.AppendUint16(b, a.Port()))
	return err
}

func readAddress(r io.Reader) (netip.AddrPort, error) {
	var b [18]byte
	if _, err := io.ReadFull(r, b[:1]); err != nil {
		return netip.AddrPort{}, err
	}
	n := 4
	switch b[0] {
	case 4:
	case 6:
		n = 16
	default:
		return netip.AddrPort{}, errors.New("invalid address family")
	}
	if _, err := io.ReadFull(r, b[:n+2]); err != nil {
		return netip.AddrPort{}, err
	}
	ip, _ := netip.AddrFromSlice(b[:n])
	return netip.AddrPortFrom(ip, binary.BigEndian.Uint16(b[n:])), nil
}

func ValidHostname(host string) bool {
	if len(host) == 0 || len(host) > 253 {
		return false
	}
	for label := range strings.SplitSeq(host, ".") {
		if len(label) == 0 || len(label) > 63 || label[0] == '-' || label[len(label)-1] == '-' {
			return false
		}
		for i := 0; i < len(label); i++ {
			c := label[i]
			if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '-') {
				return false
			}
		}
	}
	return true
}
