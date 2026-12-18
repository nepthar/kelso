package relay

import (
	"crypto/tls"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nepthar/kelso/bouncer/tunnel"
)

// Run with capacity.sh. The relay gets its own memory cgroup. Both containers
// share an isolated Linux loopback so we can exercise the real address limits.
func TestCapacity(t *testing.T) {
	slots, err := strconv.Atoi(os.Getenv("BOUNCER_TEST_SLOTS"))
	if err != nil {
		t.Skip("run ./capacity.sh")
	}
	s := tunnel.State{Limit: tunnel.MaxSlots}
	for i := 0; i < tunnel.MaxNames; i++ {
		s.Names = append(s.Names, fmt.Sprintf("%02d%s", i, strings.Repeat("a", 61)+strings.Repeat("."+strings.Repeat("b", 62), 3)+"c"))
	}
	for i := range tunnel.MaxFilters {
		f := tunnel.Filter{ID: fmt.Sprintf("%064d", i), Names: s.Names}
		for range tunnel.MaxCIDRs / tunnel.MaxFilters {
			f.CIDRs = append(f.CIDRs, netip.MustParsePrefix("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff/128"))
		}
		s.Filters = append(s.Filters, f)
	}
	c := home(t, "127.0.0.1:43010", s)
	wait(t, func() bool { return c.Status().Slots == slots })
	server, client := certificates(t)
	client.ServerName = s.Names[0]
	client.InsecureSkipVerify = true // Synthetic 253-byte names for the load run.
	payload := make([]byte, 1<<20)
	release := make(chan struct{})
	go func() {
		for {
			conn, err := c.Accept()
			if err != nil {
				return
			}
			go func() {
				defer conn.Close()
				v := tls.Server(conn, server)
				if v.Handshake() != nil {
					return
				}
				<-release
				v.Write(payload)
			}()
		}
	}()
	dial := func(i int) net.Conn {
		d := net.Dialer{Timeout: 5 * time.Second, LocalAddr: &net.TCPAddr{IP: net.IPv4(127, 0, 0, byte(i%64+1))}}
		v, err := d.Dial("tcp", "127.0.0.1:443")
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { v.Close() })
		return v
	}
	for i := range slots - 16 {
		v := dial(i)
		v.(*net.TCPConn).SetReadBuffer(8192)
		v.SetDeadline(time.Now().Add(5 * time.Second))
		if err := tls.Client(v, client).Handshake(); err != nil {
			t.Fatal(i, err)
		}
	}
	close(release)
	time.Sleep(2 * time.Second)
	for i := range 256 {
		dial(i)
	}
	// A report after the hello deadline confirms how many silent connections
	// reached the table instead of being refused at admission.
	wait(t, func() bool { return c.Status().Closed["no-hostname"] == 256 })
	if n := c.Status().Visitors; n != slots-16 {
		t.Fatalf("only %d stalled visitors", n)
	}
	var wg sync.WaitGroup
	for i := range 20 {
		v := dial(i)
		wg.Go(func() {
			defer v.Close()
			v.SetDeadline(time.Now().Add(10 * time.Second))
			n, err := io.Copy(io.Discard, tls.Client(v, client))
			if n != int64(len(payload)) || err != nil {
				t.Errorf("visit %d: %d bytes, %v", i, n, err)
			}
		})
		if i%10 == 9 {
			wg.Wait()
		}
	}
	t.Logf("%d stalled, 256 silent, 20 healthy downloads", slots-16)
}
