package main

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"strings"
)

const (
	tlsRecordHandshake = 0x16
	tlsClientHello     = 0x01
	tlsExtServerName   = 0x0000
	maxTLSRecordLen    = 16384
	maxTLSRecords      = 16
)

// peekClientHello reads TLS handshake record(s) until a complete ClientHello is
// assembled, returning the normalized SNI hostname and every raw wire byte read.
func peekClientHello(r io.Reader, maxBytes int) (string, []byte, error) {
	var raw []byte
	var handshake []byte
	msgLen := -1
	records := 0

	for {
		records++
		if records > maxTLSRecords {
			return "", nil, fmt.Errorf("client hello exceeds %d tls records", maxTLSRecords)
		}
		var hdr [5]byte
		if _, err := io.ReadFull(r, hdr[:]); err != nil {
			return "", nil, fmt.Errorf("read tls record header: %w", err)
		}
		if hdr[0] != tlsRecordHandshake {
			return "", nil, fmt.Errorf("expected tls handshake record (0x16), got 0x%02x", hdr[0])
		}
		if hdr[1] != 0x03 || hdr[2] > 0x04 {
			return "", nil, fmt.Errorf("unsupported tls record version 0x%02x%02x", hdr[1], hdr[2])
		}
		recLen := int(binary.BigEndian.Uint16(hdr[3:5]))
		if recLen == 0 || recLen > maxTLSRecordLen {
			return "", nil, fmt.Errorf("invalid tls record length %d", recLen)
		}
		if len(raw)+5+recLen > maxBytes {
			return "", nil, fmt.Errorf("client hello exceeds %d bytes", maxBytes)
		}

		payload := make([]byte, recLen)
		if _, err := io.ReadFull(r, payload); err != nil {
			return "", nil, fmt.Errorf("read tls record payload: %w", err)
		}
		raw = append(raw, hdr[:]...)
		raw = append(raw, payload...)
		handshake = append(handshake, payload...)

		if msgLen < 0 && len(handshake) >= 4 {
			if handshake[0] != tlsClientHello {
				return "", nil, fmt.Errorf("expected ClientHello (0x01), got 0x%02x", handshake[0])
			}
			msgLen = int(handshake[1])<<16 | int(handshake[2])<<8 | int(handshake[3])
			if 4+msgLen > maxBytes {
				return "", nil, fmt.Errorf("ClientHello length %d exceeds limit %d", msgLen, maxBytes)
			}
		}
		if msgLen >= 0 && len(handshake) >= 4+msgLen {
			sni, err := parseClientHelloSNI(handshake[4 : 4+msgLen])
			if err != nil {
				return "", nil, err
			}
			return sni, raw, nil
		}
	}
}

func parseClientHelloSNI(b []byte) (string, error) {
	// legacy_version (2) + random (32)
	if len(b) < 34 {
		return "", errors.New("truncated ClientHello")
	}
	b = b[34:]

	// legacy_session_id (1-byte length prefix)
	if len(b) < 1 {
		return "", errors.New("truncated session_id")
	}
	sidLen := int(b[0])
	if len(b) < 1+sidLen {
		return "", errors.New("truncated session_id body")
	}
	b = b[1+sidLen:]

	// cipher_suites (2-byte length prefix)
	if len(b) < 2 {
		return "", errors.New("truncated cipher_suites")
	}
	csLen := int(binary.BigEndian.Uint16(b[:2]))
	if csLen == 0 || csLen%2 != 0 || len(b) < 2+csLen {
		return "", errors.New("invalid cipher_suites")
	}
	b = b[2+csLen:]

	// legacy_compression_methods (1-byte length prefix)
	if len(b) < 1 {
		return "", errors.New("truncated compression_methods")
	}
	cmLen := int(b[0])
	if cmLen == 0 || len(b) < 1+cmLen {
		return "", errors.New("invalid compression_methods")
	}
	b = b[1+cmLen:]

	// extensions (2-byte length prefix)
	if len(b) < 2 {
		return "", errors.New("ClientHello has no extensions")
	}
	extTotal := int(binary.BigEndian.Uint16(b[:2]))
	if len(b) < 2+extTotal {
		return "", errors.New("truncated extensions")
	}
	exts := b[2 : 2+extTotal]

	for len(exts) >= 4 {
		extType := binary.BigEndian.Uint16(exts[:2])
		extLen := int(binary.BigEndian.Uint16(exts[2:4]))
		if len(exts) < 4+extLen {
			return "", errors.New("truncated extension body")
		}
		data := exts[4 : 4+extLen]
		exts = exts[4+extLen:]

		if extType == tlsExtServerName {
			return parseSNIExtension(data)
		}
	}
	return "", errors.New("ClientHello has no SNI extension")
}

func parseSNIExtension(b []byte) (string, error) {
	if len(b) < 2 {
		return "", errors.New("truncated SNI extension")
	}
	listLen := int(binary.BigEndian.Uint16(b[:2]))
	if len(b) < 2+listLen {
		return "", errors.New("truncated SNI list")
	}
	list := b[2 : 2+listLen]

	for len(list) >= 3 {
		nameType := list[0]
		nameLen := int(binary.BigEndian.Uint16(list[1:3]))
		if len(list) < 3+nameLen {
			return "", errors.New("truncated SNI entry")
		}
		name := list[3 : 3+nameLen]
		list = list[3+nameLen:]
		if nameType == 0x00 && len(name) > 0 {
			sni := strings.TrimSuffix(strings.ToLower(string(name)), ".")
			if !validHostname(sni) {
				return "", fmt.Errorf("invalid SNI host_name %q", string(name))
			}
			return sni, nil
		}
	}
	return "", errors.New("SNI extension has no host_name")
}
