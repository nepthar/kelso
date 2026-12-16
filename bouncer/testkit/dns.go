package testkit

import (
	"net"
	"testing"

	"github.com/miekg/dns"
)

// Key is a relay key for tests.
const Key = "test-key-0123456789abcdef0123456789abcdef"

// ServeDNS answers DNS on a loopback UDP port, and TCP on the same port when
// withTCP is set, until the test ends. It returns the address.
func ServeDNS(t testing.TB, handler dns.Handler, withTCP bool) string {
	t.Helper()
	pc, err := net.ListenPacket("udp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	servers := []*dns.Server{{PacketConn: pc, Handler: handler}}
	if withTCP {
		l, err := net.Listen("tcp", pc.LocalAddr().String())
		if err != nil {
			t.Fatal(err)
		}
		servers = append(servers, &dns.Server{Listener: l, Handler: handler})
	}
	for _, s := range servers {
		started := make(chan struct{})
		s.NotifyStartedFunc = func() { close(started) }
		go func() { _ = s.ActivateAndServe() }()
		<-started
		t.Cleanup(func() { _ = s.Shutdown() })
	}
	return pc.LocalAddr().String()
}

// ServeGoodCAA answers every CAA query with a record that allows only dns-01,
// as a relay with -allow-suffix requires.
func ServeGoodCAA(t testing.TB) string {
	return ServeDNS(t, dns.HandlerFunc(func(w dns.ResponseWriter, req *dns.Msg) {
		m := new(dns.Msg)
		m.SetReply(req)
		rr, err := dns.NewRR(req.Question[0].Name + ` 300 IN CAA 0 issue "letsencrypt.org; validationmethods=dns-01"`)
		if err != nil {
			t.Error(err)
		}
		m.Answer = append(m.Answer, rr)
		_ = w.WriteMsg(m)
	}), false)
}
