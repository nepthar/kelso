package main

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net/netip"
)

var proxyV2Sig = [12]byte{
	0x0D, 0x0A, 0x0D, 0x0A, 0x00, 0x0D, 0x0A, 0x51, 0x55, 0x49, 0x54, 0x0A,
}

const (
	proxyV2CmdLocal = 0x20
	proxyV2CmdProxy = 0x21
	proxyV2TCP4     = 0x11
	proxyV2TCP6     = 0x21
	maxProxyV2Len   = 4096
)

func encodeProxyV2(src, dst netip.AddrPort) ([]byte, error) {
	if !src.IsValid() || !dst.IsValid() {
		return nil, errors.New("invalid src or dst address")
	}
	sAddr := src.Addr().Unmap()
	dAddr := dst.Addr().Unmap()

	if sAddr.Is4() && dAddr.Is4() {
		buf := make([]byte, 16+12)
		copy(buf[:12], proxyV2Sig[:])
		buf[12] = proxyV2CmdProxy
		buf[13] = proxyV2TCP4
		binary.BigEndian.PutUint16(buf[14:16], 12)
		s4 := sAddr.As4()
		d4 := dAddr.As4()
		copy(buf[16:20], s4[:])
		copy(buf[20:24], d4[:])
		binary.BigEndian.PutUint16(buf[24:26], src.Port())
		binary.BigEndian.PutUint16(buf[26:28], dst.Port())
		return buf, nil
	}

	buf := make([]byte, 16+36)
	copy(buf[:12], proxyV2Sig[:])
	buf[12] = proxyV2CmdProxy
	buf[13] = proxyV2TCP6
	binary.BigEndian.PutUint16(buf[14:16], 36)
	s16 := sAddr.As16()
	d16 := dAddr.As16()
	copy(buf[16:32], s16[:])
	copy(buf[32:48], d16[:])
	binary.BigEndian.PutUint16(buf[48:50], src.Port())
	binary.BigEndian.PutUint16(buf[50:52], dst.Port())
	return buf, nil
}

func readProxyV2(r io.Reader) (src, dst netip.AddrPort, raw []byte, err error) {
	var hdr [16]byte
	if _, err = io.ReadFull(r, hdr[:]); err != nil {
		return netip.AddrPort{}, netip.AddrPort{}, nil, fmt.Errorf("read proxy v2 header: %w", err)
	}
	if !bytes.Equal(hdr[:12], proxyV2Sig[:]) {
		return netip.AddrPort{}, netip.AddrPort{}, nil, errors.New("invalid proxy v2 signature")
	}
	if hdr[12]&0xF0 != 0x20 {
		return netip.AddrPort{}, netip.AddrPort{}, nil, fmt.Errorf("unsupported proxy version 0x%02x", hdr[12])
	}
	if hdr[12] != proxyV2CmdProxy {
		return netip.AddrPort{}, netip.AddrPort{}, nil, fmt.Errorf("unsupported proxy v2 command 0x%02x", hdr[12])
	}

	var wantLen int
	switch hdr[13] {
	case proxyV2TCP4:
		wantLen = 12
	case proxyV2TCP6:
		wantLen = 36
	default:
		return netip.AddrPort{}, netip.AddrPort{}, nil, fmt.Errorf("unsupported proxy v2 family/proto 0x%02x", hdr[13])
	}

	payloadLen := int(binary.BigEndian.Uint16(hdr[14:16]))
	if payloadLen != wantLen {
		return netip.AddrPort{}, netip.AddrPort{}, nil, fmt.Errorf("invalid proxy v2 payload length %d (want %d)", payloadLen, wantLen)
	}

	raw = make([]byte, 16+payloadLen)
	copy(raw[:16], hdr[:])
	if _, err = io.ReadFull(r, raw[16:]); err != nil {
		return netip.AddrPort{}, netip.AddrPort{}, nil, fmt.Errorf("read proxy v2 payload: %w", err)
	}

	p := raw[16:]
	switch hdr[13] {
	case proxyV2TCP4:
		sIP := netip.AddrFrom4([4]byte(p[0:4]))
		dIP := netip.AddrFrom4([4]byte(p[4:8]))
		sPort := binary.BigEndian.Uint16(p[8:10])
		dPort := binary.BigEndian.Uint16(p[10:12])
		return netip.AddrPortFrom(sIP, sPort), netip.AddrPortFrom(dIP, dPort), raw, nil
	case proxyV2TCP6:
		sIP := netip.AddrFrom16([16]byte(p[0:16])).Unmap()
		dIP := netip.AddrFrom16([16]byte(p[16:32])).Unmap()
		sPort := binary.BigEndian.Uint16(p[32:34])
		dPort := binary.BigEndian.Uint16(p[34:36])
		return netip.AddrPortFrom(sIP, sPort), netip.AddrPortFrom(dIP, dPort), raw, nil
	}
	return netip.AddrPort{}, netip.AddrPort{}, nil, errors.New("unreachable")
}
