package sni

import (
	"bytes"
	"crypto/tls"
	"encoding/binary"
	"io"
	"net"
	"strings"
	"testing"
	"testing/iotest"
)

func captureClientHello(t *testing.T, serverName string) []byte {
	t.Helper()
	c1, c2 := net.Pipe()
	defer c1.Close()
	defer c2.Close()
	go func() { _ = tls.Client(c1, &tls.Config{ServerName: serverName}).Handshake() }()

	var hdr [5]byte
	if _, err := io.ReadFull(c2, hdr[:]); err != nil {
		t.Fatal(err)
	}
	body := make([]byte, binary.BigEndian.Uint16(hdr[3:5]))
	if _, err := io.ReadFull(c2, body); err != nil {
		t.Fatal(err)
	}
	return append(hdr[:], body...)
}

func TestPeek(t *testing.T) {
	hello := captureClientHello(t, "App.Example.COM")
	payload := hello[5:]
	half := len(payload) / 2
	var split bytes.Buffer
	split.Write([]byte{0x16, 0x03, 0x01, byte(half >> 8), byte(half)})
	split.Write(payload[:half])
	rest := len(payload) - half
	split.Write([]byte{0x16, 0x03, 0x01, byte(rest >> 8), byte(rest)})
	split.Write(payload[half:])

	for name, in := range map[string][]byte{"whole": hello, "split across records": split.Bytes()} {
		for _, r := range []io.Reader{bytes.NewReader(in), iotest.OneByteReader(bytes.NewReader(in))} {
			got, raw, err := Peek(r, MaxRecordLen)
			if err != nil {
				t.Fatalf("%s: %v", name, err)
			}
			if got != "app.example.com" || !bytes.Equal(raw, in) {
				t.Fatalf("%s: got %q, raw preserved=%v", name, got, bytes.Equal(raw, in))
			}
		}
	}
}

func TestPeekRejects(t *testing.T) {
	hello := captureClientHello(t, "app.example.com")
	var many bytes.Buffer
	for i := 0; i < maxRecords+1; i++ {
		many.Write([]byte{0x16, 0x03, 0x01, 0x00, 0x01, hello[5+i]})
	}
	cases := []struct {
		name string
		in   []byte
		max  int
	}{
		{"plain HTTP", []byte("GET / HTTP/1.1\r\n\r\n"), MaxRecordLen},
		{"too many records", many.Bytes(), MaxRecordLen},
		{"over the byte limit", hello, len(hello) - 1},
	}
	for _, tc := range cases {
		if _, _, err := Peek(bytes.NewReader(tc.in), tc.max); err == nil {
			t.Errorf("%s: expected an error", tc.name)
		}
	}

	spaced := []byte{0x00, 0x0d, 0x00, 0x00, 0x0a, ' ', 'a', '.', 'b', '.', 'c', 'o', 'm', ' ', ' '}
	if _, err := parseServerName(spaced); err == nil {
		t.Error("expected a server name with spaces to be refused")
	}
}

func TestValidName(t *testing.T) {
	for _, bad := range []string{"", "-a.com", "a-.com", "a_b.com", "a..b.com", "*.com", "*.*.example.com", "a.*.example.com", "foo bar", strings.Repeat("a", 64) + ".com"} {
		if ValidName(bad) {
			t.Errorf("ValidName(%q) = true", bad)
		}
	}
	for _, good := range []string{"example.com", "a-1.example.com", "*.example.com"} {
		if !ValidName(good) {
			t.Errorf("ValidName(%q) = false", good)
		}
	}
}

func TestMatches(t *testing.T) {
	cases := []struct {
		pattern, host string
		want          bool
	}{
		{"a.example.com", "a.example.com", true},
		{"*.example.com", "a.example.com", true},
		{"*.example.com", "example.com", false},
		{"*.example.com", "a.b.example.com", false},
		{"*.example.com", "*.example.com", true},
		{"a.example.com", "b.example.com", false},
	}
	for _, tc := range cases {
		if got := Matches(tc.pattern, tc.host); got != tc.want {
			t.Errorf("Matches(%q, %q) = %v", tc.pattern, tc.host, got)
		}
	}
}

func TestParseServerNameRejectsDuplicates(t *testing.T) {
	// Two host_name entries inside one server_name extension.
	entry := func(h string) []byte {
		b := []byte{0, byte(len(h) >> 8), byte(len(h))}
		return append(b, h...)
	}
	list := append(entry("a.example.com"), entry("b.example.com")...)
	ext := append([]byte{byte(len(list) >> 8), byte(len(list))}, list...)
	if _, err := parseServerName(ext); err == nil {
		t.Fatal("expected duplicate host_name in server_name extension to be rejected")
	}
}
