package main

import (
	"context"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"testing"
	"time"

	"golang.org/x/net/dns/dnsmessage"
)

func buildDNSQuery(t *testing.T, id uint16, opcode dnsmessage.OpCode, response bool, qs ...dnsmessage.Question) []byte {
	t.Helper()
	b := dnsmessage.NewBuilder(nil, dnsmessage.Header{
		ID:               id,
		Response:         response,
		OpCode:           opcode,
		RecursionDesired: true,
	})
	if err := b.StartQuestions(); err != nil {
		t.Fatal(err)
	}
	for _, q := range qs {
		if err := b.Question(q); err != nil {
			t.Fatal(err)
		}
	}
	raw, err := b.Finish()
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func parseDNS(t *testing.T, raw []byte) (dnsmessage.Header, []dnsmessage.Resource) {
	t.Helper()
	var p dnsmessage.Parser
	h, err := p.Start(raw)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := p.AllQuestions(); err != nil {
		t.Fatal(err)
	}
	ans, err := p.AllAnswers()
	if err != nil {
		t.Fatal(err)
	}
	return h, ans
}

func dnsQuestion(t *testing.T, name string, typ dnsmessage.Type) dnsmessage.Question {
	t.Helper()
	n, err := dnsmessage.NewName(name)
	if err != nil {
		t.Fatal(err)
	}
	return dnsmessage.Question{Name: n, Type: typ, Class: dnsmessage.ClassINET}
}

func TestDNSServerAnswersWithArrivalAddress(t *testing.T) {
	pc, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer pc.Close()
	ln, err := net.Listen("tcp4", pc.LocalAddr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	resolves := func(string) bool { return true }
	go serveDNSUDP(pc, resolves)
	go serveDNSTCP(ln, resolves)

	for _, network := range []string{"udp", "tcp"} {
		r := &net.Resolver{PreferGo: true, Dial: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{Timeout: time.Second}).DialContext(ctx, network, pc.LocalAddr().String())
		}}
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		addrs, err := r.LookupIP(ctx, "ip4", "anything.example.com")
		cancel()
		if err != nil || len(addrs) != 1 || !addrs[0].Equal(net.IPv4(127, 0, 0, 1)) {
			t.Errorf("%s: got %v, %v", network, addrs, err)
		}
	}
}

func TestDNSAnswerCases(t *testing.T) {
	self := [4]byte{10, 0, 0, 2}
	resolves := func(name string) bool { return name == "ok.example.com." }

	t.Run("rejects response packet", func(t *testing.T) {
		q := buildDNSQuery(t, 1, 0, true, dnsQuestion(t, "ok.example.com.", dnsmessage.TypeA))
		if _, err := dnsAnswer(q, self, resolves); !errors.Is(err, errDNSResponse) {
			t.Fatalf("got %v, want errDNSResponse", err)
		}
	})

	t.Run("non-zero opcode returns NOTIMP", func(t *testing.T) {
		q := buildDNSQuery(t, 2, 4, false, dnsQuestion(t, "ok.example.com.", dnsmessage.TypeA))
		raw, err := dnsAnswer(q, self, resolves)
		if err != nil {
			t.Fatal(err)
		}
		h, ans := parseDNS(t, raw)
		if !h.Response || h.ID != 2 || h.RCode != dnsmessage.RCodeNotImplemented || len(ans) != 0 {
			t.Fatalf("got header=%+v answers=%d", h, len(ans))
		}
	})

	t.Run("nxdomain for disallowed name", func(t *testing.T) {
		q := buildDNSQuery(t, 3, 0, false, dnsQuestion(t, "blocked.example.com.", dnsmessage.TypeA))
		raw, err := dnsAnswer(q, self, resolves)
		if err != nil {
			t.Fatal(err)
		}
		h, ans := parseDNS(t, raw)
		if h.RCode != dnsmessage.RCodeNameError || len(ans) != 0 {
			t.Fatalf("got rcode=%v answers=%d", h.RCode, len(ans))
		}
	})

	for _, typ := range []dnsmessage.Type{dnsmessage.TypeAAAA, dnsmessage.TypeTXT, dnsmessage.TypeMX} {
		t.Run("nodata for "+typ.String(), func(t *testing.T) {
			q := buildDNSQuery(t, 4, 0, false, dnsQuestion(t, "ok.example.com.", typ))
			raw, err := dnsAnswer(q, self, resolves)
			if err != nil {
				t.Fatal(err)
			}
			h, ans := parseDNS(t, raw)
			if h.RCode != dnsmessage.RCodeSuccess || len(ans) != 0 {
				t.Fatalf("got rcode=%v answers=%d", h.RCode, len(ans))
			}
		})
	}

	t.Run("multi-question answers only known A", func(t *testing.T) {
		q := buildDNSQuery(t, 5, 0, false,
			dnsQuestion(t, "blocked.example.com.", dnsmessage.TypeA),
			dnsQuestion(t, "ok.example.com.", dnsmessage.TypeA),
		)
		raw, err := dnsAnswer(q, self, resolves)
		if err != nil {
			t.Fatal(err)
		}
		h, ans := parseDNS(t, raw)
		if h.RCode != dnsmessage.RCodeSuccess || len(ans) != 1 {
			t.Fatalf("got rcode=%v answers=%d", h.RCode, len(ans))
		}
		ar, ok := ans[0].Body.(*dnsmessage.AResource)
		if !ok || ar.A != self {
			t.Fatalf("got answer %+v", ans[0])
		}
	})
}

func TestDNSTCPFramingAndLimits(t *testing.T) {
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	go serveDNSTCP(ln, func(name string) bool { return name == "ok.example.com." })

	// Multiple queries on one TCP connection.
	c, err := net.DialTimeout("tcp4", ln.Addr().String(), time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	c.SetDeadline(time.Now().Add(2 * time.Second))
	for _, id := range []uint16{10, 11} {
		q := buildDNSQuery(t, id, 0, false, dnsQuestion(t, "ok.example.com.", dnsmessage.TypeA))
		var hdr [2]byte
		binary.BigEndian.PutUint16(hdr[:], uint16(len(q)))
		if _, err := c.Write(append(hdr[:], q...)); err != nil {
			t.Fatal(err)
		}
		if _, err := io.ReadFull(c, hdr[:]); err != nil {
			t.Fatal(err)
		}
		resp := make([]byte, binary.BigEndian.Uint16(hdr[:]))
		if _, err := io.ReadFull(c, resp); err != nil {
			t.Fatal(err)
		}
		h, ans := parseDNS(t, resp)
		if h.ID != id || len(ans) != 1 {
			t.Fatalf("id=%d: got header=%+v answers=%d", id, h, len(ans))
		}
	}

	// Zero-length and oversized queries close the connection.
	for _, badLen := range []uint16{0, maxDNSTCPQuery + 1} {
		bad, err := net.DialTimeout("tcp4", ln.Addr().String(), time.Second)
		if err != nil {
			t.Fatal(err)
		}
		bad.SetDeadline(time.Now().Add(time.Second))
		var hdr [2]byte
		binary.BigEndian.PutUint16(hdr[:], badLen)
		bad.Write(hdr[:])
		var one [1]byte
		if n, err := bad.Read(one[:]); err == nil || n != 0 {
			t.Errorf("qlen=%d: expected close, got n=%d err=%v", badLen, n, err)
		}
		bad.Close()
	}

	// Connection limit rejects the (maxDNSTCPConns+1)th connection.
	held := make([]net.Conn, 0, maxDNSTCPConns)
	defer func() {
		for _, h := range held {
			h.Close()
		}
	}()
	c.Close()
	for range maxDNSTCPConns {
		h, err := net.DialTimeout("tcp4", ln.Addr().String(), time.Second)
		if err != nil {
			t.Fatal(err)
		}
		held = append(held, h)
	}
	// Send one byte on each held conn? Not needed once accepted, wait briefly for accept loop.
	var closed bool
	for range 20 {
		extra, err := net.DialTimeout("tcp4", ln.Addr().String(), time.Second)
		if err != nil {
			closed = true
			break
		}
		extra.SetDeadline(time.Now().Add(200 * time.Millisecond))
		var one [1]byte
		_, err = extra.Read(one[:])
		extra.Close()
		if errors.Is(err, io.EOF) {
			closed = true
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if !closed {
		t.Fatal("expected connection over maxDNSTCPConns to be closed")
	}
}
