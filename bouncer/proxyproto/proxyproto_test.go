package proxyproto

import (
	"bytes"
	"encoding/binary"
	"net/netip"
	"testing"
)

func TestRoundTrip(t *testing.T) {
	cases := []struct {
		name, src, dst, wantSrc, wantDst string
		wantLen                          int
	}{
		{"ipv4", "203.0.113.42:54321", "198.51.100.7:443", "203.0.113.42:54321", "198.51.100.7:443", 28},
		{"ipv4-mapped", "[::ffff:203.0.113.42]:54321", "[::ffff:198.51.100.7]:443", "203.0.113.42:54321", "198.51.100.7:443", 28},
		{"ipv6", "[2001:db8::1]:12345", "[2001:db8::2]:443", "[2001:db8::1]:12345", "[2001:db8::2]:443", 52},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			enc, err := Encode(netip.MustParseAddrPort(tc.src), netip.MustParseAddrPort(tc.dst))
			if err != nil {
				t.Fatal(err)
			}
			if len(enc) != tc.wantLen {
				t.Fatalf("len=%d, want %d", len(enc), tc.wantLen)
			}
			src, dst, raw, err := Read(bytes.NewReader(enc))
			if err != nil {
				t.Fatal(err)
			}
			if src.String() != tc.wantSrc || dst.String() != tc.wantDst {
				t.Fatalf("got (%s, %s), want (%s, %s)", src, dst, tc.wantSrc, tc.wantDst)
			}
			if !bytes.Equal(raw, enc) {
				t.Fatal("raw header mismatch")
			}
		})
	}
}

func TestReadRejects(t *testing.T) {
	local := make([]byte, 16)
	copy(local, signature[:])
	local[12] = 0x20

	extra, _ := Encode(netip.MustParseAddrPort("203.0.113.1:1234"), netip.MustParseAddrPort("198.51.100.1:443"))
	binary.BigEndian.PutUint16(extra[14:16], 16)
	extra = append(extra, 0, 0, 0, 0)

	for name, in := range map[string][]byte{
		"bad signature": []byte("not-a-proxy-header-at-all"),
		"LOCAL command": local,
		"TLV bytes":     extra,
	} {
		if _, _, _, err := Read(bytes.NewReader(in)); err == nil {
			t.Errorf("%s: expected an error", name)
		}
	}
}
