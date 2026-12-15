// Package proxyproto encodes and reads PROXY protocol v2 headers for TCP over
// IPv4 and IPv6. It accepts only the PROXY command with no TLVs.
package proxyproto

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net/netip"
)

var signature = [12]byte{
	0x0D, 0x0A, 0x0D, 0x0A, 0x00, 0x0D, 0x0A, 0x51, 0x55, 0x49, 0x54, 0x0A,
}

const (
	cmdProxy = 0x21
	tcp4     = 0x11
	tcp6     = 0x21
)

// Encode returns a header carrying src and dst. IPv4-mapped IPv6 addresses are
// sent as IPv4 when both ends are IPv4.
func Encode(src, dst netip.AddrPort) ([]byte, error) {
	if !src.IsValid() || !dst.IsValid() {
		return nil, errors.New("invalid source or destination address")
	}
	s, d := src.Addr().Unmap(), dst.Addr().Unmap()

	if s.Is4() && d.Is4() {
		buf := make([]byte, 16+12)
		copy(buf, signature[:])
		buf[12], buf[13] = cmdProxy, tcp4
		binary.BigEndian.PutUint16(buf[14:16], 12)
		s4, d4 := s.As4(), d.As4()
		copy(buf[16:20], s4[:])
		copy(buf[20:24], d4[:])
		binary.BigEndian.PutUint16(buf[24:26], src.Port())
		binary.BigEndian.PutUint16(buf[26:28], dst.Port())
		return buf, nil
	}

	buf := make([]byte, 16+36)
	copy(buf, signature[:])
	buf[12], buf[13] = cmdProxy, tcp6
	binary.BigEndian.PutUint16(buf[14:16], 36)
	s16, d16 := s.As16(), d.As16()
	copy(buf[16:32], s16[:])
	copy(buf[32:48], d16[:])
	binary.BigEndian.PutUint16(buf[48:50], src.Port())
	binary.BigEndian.PutUint16(buf[50:52], dst.Port())
	return buf, nil
}

// Read consumes one header from r and returns the addresses and the raw bytes.
func Read(r io.Reader) (src, dst netip.AddrPort, raw []byte, err error) {
	var hdr [16]byte
	if _, err = io.ReadFull(r, hdr[:]); err != nil {
		return src, dst, nil, fmt.Errorf("read PROXY v2 header: %w", err)
	}
	if !bytes.Equal(hdr[:12], signature[:]) {
		return src, dst, nil, errors.New("invalid PROXY v2 signature")
	}
	if hdr[12] != cmdProxy {
		return src, dst, nil, fmt.Errorf("unsupported PROXY v2 version/command 0x%02x", hdr[12])
	}
	var want int
	switch hdr[13] {
	case tcp4:
		want = 12
	case tcp6:
		want = 36
	default:
		return src, dst, nil, fmt.Errorf("unsupported PROXY v2 family/protocol 0x%02x", hdr[13])
	}
	if n := int(binary.BigEndian.Uint16(hdr[14:16])); n != want {
		return src, dst, nil, fmt.Errorf("invalid PROXY v2 payload length %d (want %d)", n, want)
	}

	raw = make([]byte, 16+want)
	copy(raw, hdr[:])
	if _, err = io.ReadFull(r, raw[16:]); err != nil {
		return src, dst, nil, fmt.Errorf("read PROXY v2 payload: %w", err)
	}
	p := raw[16:]
	if hdr[13] == tcp4 {
		src = netip.AddrPortFrom(netip.AddrFrom4([4]byte(p[0:4])), binary.BigEndian.Uint16(p[8:10]))
		dst = netip.AddrPortFrom(netip.AddrFrom4([4]byte(p[4:8])), binary.BigEndian.Uint16(p[10:12]))
		return src, dst, raw, nil
	}
	src = netip.AddrPortFrom(netip.AddrFrom16([16]byte(p[0:16])).Unmap(), binary.BigEndian.Uint16(p[32:34]))
	dst = netip.AddrPortFrom(netip.AddrFrom16([16]byte(p[16:32])).Unmap(), binary.BigEndian.Uint16(p[34:36]))
	return src, dst, raw, nil
}
