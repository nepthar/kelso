// Package sni reads the server name from a TLS ClientHello without terminating
// TLS, and owns the hostname rules shared by the relay and the tunnel client.
package sni

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"strings"
)

const (
	recordHandshake = 0x16
	clientHello     = 0x01
	extServerName   = 0x0000
	maxRecords      = 16

	// MaxRecordLen is the largest TLS record and the default limit for Peek.
	MaxRecordLen = 16384
)

// Peek reads TLS handshake records until a complete ClientHello is assembled.
// It returns the normalized server name and every byte read, so the caller can
// replay them.
func Peek(r io.Reader, maxBytes int) (string, []byte, error) {
	var raw, handshake []byte
	msgLen := -1
	for records := 1; ; records++ {
		if records > maxRecords {
			return "", nil, fmt.Errorf("ClientHello spans more than %d TLS records", maxRecords)
		}
		var hdr [5]byte
		if _, err := io.ReadFull(r, hdr[:]); err != nil {
			return "", nil, fmt.Errorf("read TLS record header: %w", err)
		}
		if hdr[0] != recordHandshake {
			return "", nil, fmt.Errorf("expected a TLS handshake record (0x16), got 0x%02x", hdr[0])
		}
		if hdr[1] != 0x03 || hdr[2] > 0x04 {
			return "", nil, fmt.Errorf("unsupported TLS record version 0x%02x%02x", hdr[1], hdr[2])
		}
		recLen := int(binary.BigEndian.Uint16(hdr[3:5]))
		if recLen == 0 || recLen > MaxRecordLen {
			return "", nil, fmt.Errorf("invalid TLS record length %d", recLen)
		}
		if len(raw)+5+recLen > maxBytes {
			return "", nil, fmt.Errorf("ClientHello exceeds %d bytes", maxBytes)
		}
		payload := make([]byte, recLen)
		if _, err := io.ReadFull(r, payload); err != nil {
			return "", nil, fmt.Errorf("read TLS record payload: %w", err)
		}
		raw = append(append(raw, hdr[:]...), payload...)
		handshake = append(handshake, payload...)

		if msgLen < 0 && len(handshake) >= 4 {
			if handshake[0] != clientHello {
				return "", nil, fmt.Errorf("expected a ClientHello (0x01), got 0x%02x", handshake[0])
			}
			msgLen = int(handshake[1])<<16 | int(handshake[2])<<8 | int(handshake[3])
			if 4+msgLen > maxBytes {
				return "", nil, fmt.Errorf("ClientHello length %d exceeds %d bytes", msgLen, maxBytes)
			}
		}
		if msgLen >= 0 && len(handshake) >= 4+msgLen {
			name, err := parseClientHello(handshake[4 : 4+msgLen])
			if err != nil {
				return "", nil, err
			}
			return name, raw, nil
		}
	}
}

func parseClientHello(b []byte) (string, error) {
	// legacy_version (2) + random (32)
	if len(b) < 35 {
		return "", errors.New("truncated ClientHello")
	}
	b = b[34:]
	sidLen := int(b[0])
	if len(b) < 1+sidLen+2 {
		return "", errors.New("truncated ClientHello session id")
	}
	b = b[1+sidLen:]
	csLen := int(binary.BigEndian.Uint16(b[:2]))
	if csLen == 0 || csLen%2 != 0 || len(b) < 2+csLen+1 {
		return "", errors.New("invalid ClientHello cipher suites")
	}
	b = b[2+csLen:]
	cmLen := int(b[0])
	if cmLen == 0 || len(b) < 1+cmLen {
		return "", errors.New("invalid ClientHello compression methods")
	}
	b = b[1+cmLen:]
	if len(b) < 2 {
		return "", errors.New("ClientHello has no extensions")
	}
	extTotal := int(binary.BigEndian.Uint16(b[:2]))
	if len(b) < 2+extTotal {
		return "", errors.New("truncated ClientHello extensions")
	}
	exts := b[2 : 2+extTotal]
	var host string
	found := false
	for len(exts) >= 4 {
		extType := binary.BigEndian.Uint16(exts[:2])
		extLen := int(binary.BigEndian.Uint16(exts[2:4]))
		if len(exts) < 4+extLen {
			return "", errors.New("truncated ClientHello extension")
		}
		data := exts[4 : 4+extLen]
		exts = exts[4+extLen:]
		if extType == extServerName {
			if found {
				return "", errors.New("duplicate server name extension")
			}
			var err error
			host, err = parseServerName(data)
			if err != nil {
				return "", err
			}
			found = true
		}
	}
	if !found {
		return "", errors.New("ClientHello has no server name")
	}
	return host, nil
}

func parseServerName(b []byte) (string, error) {
	if len(b) < 2 {
		return "", errors.New("truncated server name extension")
	}
	listLen := int(binary.BigEndian.Uint16(b[:2]))
	if len(b) < 2+listLen {
		return "", errors.New("truncated server name list")
	}
	list := b[2 : 2+listLen]
	var host string
	for len(list) >= 3 {
		nameType := list[0]
		nameLen := int(binary.BigEndian.Uint16(list[1:3]))
		if len(list) < 3+nameLen {
			return "", errors.New("truncated server name entry")
		}
		name := list[3 : 3+nameLen]
		list = list[3+nameLen:]
		if nameType == 0 && len(name) > 0 {
			if host != "" {
				return "", errors.New("duplicate host name in server name extension")
			}
			h := strings.TrimSuffix(strings.ToLower(string(name)), ".")
			if !ValidHostname(h) {
				return "", fmt.Errorf("invalid server name %q", string(name))
			}
			host = h
		}
	}
	if host == "" {
		return "", errors.New("server name extension has no host name")
	}
	return host, nil
}

// Normalize lowercases a name and drops surrounding space and a trailing dot.
func Normalize(s string) string {
	return strings.TrimSuffix(strings.ToLower(strings.TrimSpace(s)), ".")
}

// ValidName reports whether name is a hostname or a single-label wildcard
// such as *.example.com.
func ValidName(name string) bool {
	if rest, ok := strings.CutPrefix(name, "*."); ok {
		return strings.Contains(rest, ".") && ValidHostname(rest)
	}
	return ValidHostname(name)
}

// ValidHostname checks RFC 1123 syntax: labels of 1-63 letters, digits and
// inner hyphens, 253 bytes in all.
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

// Matches reports whether host equals pattern or, for a pattern *.example.com,
// is exactly one label under example.com.
func Matches(pattern, host string) bool {
	if pattern == host {
		return true
	}
	base, ok := strings.CutPrefix(pattern, "*.")
	if !ok {
		return false
	}
	label, rest, ok := strings.Cut(host, ".")
	return ok && label != "" && label != "*" && rest == base
}
