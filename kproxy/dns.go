package main

import (
	"encoding/binary"
	"errors"
	"io"
	"log"
	"net"
	"time"

	"golang.org/x/net/dns/dnsmessage"
	"golang.org/x/net/ipv4"
)

const (
	dnsTTL         = 60
	maxDNSTCPConns = 64
	maxDNSTCPQuery = 4096
)

var errDNSResponse = errors.New("dns packet is already a response")

func dnsAnswer(query []byte, self [4]byte, resolves func(string) bool) ([]byte, error) {
	return dnsAnswerBuf(nil, query, self, resolves)
}

func dnsAnswerBuf(buf, query []byte, self [4]byte, resolves func(string) bool) ([]byte, error) {
	var p dnsmessage.Parser
	h, err := p.Start(query)
	if err != nil {
		return nil, err
	}
	if h.Response {
		return nil, errDNSResponse
	}
	if h.OpCode != 0 {
		b := dnsmessage.NewBuilder(buf, dnsmessage.Header{
			ID:                 h.ID,
			Response:           true,
			OpCode:             h.OpCode,
			RecursionDesired:   h.RecursionDesired,
			RecursionAvailable: true,
			RCode:              dnsmessage.RCodeNotImplemented,
		})
		return b.Finish()
	}
	qs, err := p.AllQuestions()
	if err != nil {
		return nil, err
	}
	var knownArr [8]bool
	known := knownArr[:0]
	if len(qs) > len(knownArr) {
		known = make([]bool, 0, len(qs))
	}
	rcode := dnsmessage.RCodeSuccess
	if len(qs) > 0 {
		rcode = dnsmessage.RCodeNameError
	}
	for _, q := range qs {
		ok := resolves(q.Name.String())
		known = append(known, ok)
		if ok {
			rcode = dnsmessage.RCodeSuccess
		}
	}
	b := dnsmessage.NewBuilder(buf, dnsmessage.Header{
		ID:                 h.ID,
		Response:           true,
		OpCode:             h.OpCode,
		RecursionDesired:   h.RecursionDesired,
		RecursionAvailable: true,
		RCode:              rcode,
	})
	b.EnableCompression()
	if err := b.StartQuestions(); err != nil {
		return nil, err
	}
	for _, q := range qs {
		if err := b.Question(q); err != nil {
			return nil, err
		}
	}
	if err := b.StartAnswers(); err != nil {
		return nil, err
	}
	for i, q := range qs {
		if !known[i] || q.Type != dnsmessage.TypeA || q.Class != dnsmessage.ClassINET {
			continue
		}
		rh := dnsmessage.ResourceHeader{Name: q.Name, Class: q.Class, TTL: dnsTTL}
		if err := b.AResource(rh, dnsmessage.AResource{A: self}); err != nil {
			return nil, err
		}
	}
	return b.Finish()
}

// The reply goes from the address the query arrived on: on a socket bound to
// every address the kernel might pick another, and the asker would drop it.
func serveDNSUDP(pc net.PacketConn, resolves func(string) bool) {
	p := ipv4.NewPacketConn(pc)
	if err := p.SetControlMessage(ipv4.FlagDst|ipv4.FlagInterface, true); err != nil {
		log.Fatalf("dns/udp: %v", err)
	}
	buf := make([]byte, 65535)
	respBuf := make([]byte, 0, 512)
	var outCM ipv4.ControlMessage
	for {
		n, cm, addr, err := p.ReadFrom(buf)
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return
			}
			log.Printf("dns/udp: %v", err)
			time.Sleep(50 * time.Millisecond)
			continue
		}
		if cm == nil || cm.Dst.To4() == nil {
			continue
		}
		resp, err := dnsAnswerBuf(respBuf[:0], buf[:n], [4]byte(cm.Dst.To4()), resolves)
		if err != nil {
			continue
		}
		if cap(resp) <= 4096 {
			respBuf = resp
		}
		outCM.Src = cm.Dst
		outCM.IfIndex = cm.IfIndex
		p.WriteTo(resp, &outCM, addr)
	}
}

func serveDNSTCP(ln net.Listener, resolves func(string) bool) {
	slots := make(chan struct{}, maxDNSTCPConns)
	for {
		c, err := ln.Accept()
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return
			}
			log.Printf("dns/tcp: %v", err)
			time.Sleep(50 * time.Millisecond)
			continue
		}
		self := c.LocalAddr().(*net.TCPAddr).IP.To4()
		if self == nil {
			c.Close()
			continue
		}
		select {
		case slots <- struct{}{}:
		default:
			c.Close()
			continue
		}
		go func() {
			defer func() {
				c.Close()
				<-slots
			}()
			qbuf := make([]byte, maxDNSTCPQuery)
			respBuf := make([]byte, 2, 514)
			for {
				c.SetDeadline(time.Now().Add(10 * time.Second))
				var l [2]byte
				if _, err := io.ReadFull(c, l[:]); err != nil {
					return
				}
				qlen := int(binary.BigEndian.Uint16(l[:]))
				if qlen == 0 || qlen > maxDNSTCPQuery {
					return
				}
				if _, err := io.ReadFull(c, qbuf[:qlen]); err != nil {
					return
				}
				resp, err := dnsAnswerBuf(respBuf[:2], qbuf[:qlen], [4]byte(self), resolves)
				if err != nil {
					return
				}
				msgLen := len(resp) - 2
				if msgLen > 65535 {
					return
				}
				binary.BigEndian.PutUint16(resp[:2], uint16(msgLen))
				if _, err := c.Write(resp); err != nil {
					return
				}
				if cap(resp) <= 4096 {
					respBuf = resp
				}
			}
		}()
	}
}
