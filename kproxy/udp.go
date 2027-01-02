package main

import (
	"context"
	"errors"
	"log"
	"net"
	"sync"
	"time"
)

const (
	udpIdle        = 2 * time.Minute
	maxUDPSessions = 1024
)

type udpSession struct {
	up   net.Conn
	ctr  *counters
	addr string
}

// Each client address gets its own socket towards the target, so replies can
// be told apart; a session ends after udpIdle without traffic either way.
func (p *Proxy) relayUDP(pc net.PacketConn, stop <-chan struct{}, name string, target func() udpRule) {
	idle := p.udpIdle
	if idle <= 0 {
		idle = udpIdle
	}
	limit := p.maxUDPSessions
	if limit <= 0 {
		limit = maxUDPSessions
	}
	ctx, cancel := context.WithCancel(context.Background())
	var mu sync.Mutex
	closed := false
	sessions := map[string]udpSession{}
	dialing := map[string]bool{}
	defer func() {
		cancel()
		mu.Lock()
		closed = true
		for k, s := range sessions {
			s.up.Close()
			delete(sessions, k)
		}
		mu.Unlock()
	}()

	buf := make([]byte, 65535)
	for {
		n, client, err := pc.ReadFrom(buf)
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return
			}
			log.Printf("%s: %v", name, err)
			select {
			case <-stop:
				return
			case <-time.After(50 * time.Millisecond):
			}
			continue
		}
		rule := target()
		if rule.addr == "" {
			continue
		}
		key := client.String()
		mu.Lock()
		s, ok := sessions[key]
		if ok && s.addr != rule.addr {
			s.up.Close()
			delete(sessions, key)
			ok = false
		}
		if ok {
			mu.Unlock()
			s.ctr.bytesOut.Add(int64(n))
			s.up.SetReadDeadline(time.Now().Add(idle))
			s.up.Write(buf[:n])
			continue
		}
		if dialing[key] || len(sessions)+len(dialing) >= limit {
			mu.Unlock()
			continue
		}
		dialing[key] = true
		mu.Unlock()

		pkt := append([]byte(nil), buf[:n]...)
		go func() {
			up, err := p.dial(ctx, "udp4", rule.addr)
			if err != nil {
				mu.Lock()
				delete(dialing, key)
				mu.Unlock()
				if !errors.Is(err, context.Canceled) {
					log.Printf("%s: %v", rule.scheme, err)
				}
				return
			}
			ctr := p.stats.conn(rule.name, rule.scheme, false)
			ctr.record(Allowed, false)
			mu.Lock()
			delete(dialing, key)
			if closed {
				mu.Unlock()
				up.Close()
				return
			}
			sessions[key] = udpSession{up: up, ctr: ctr, addr: rule.addr}
			mu.Unlock()

			ctr.bytesOut.Add(int64(len(pkt)))
			up.SetReadDeadline(time.Now().Add(idle))
			up.Write(pkt)

			back := make([]byte, 65535)
			for {
				up.SetReadDeadline(time.Now().Add(idle))
				k, err := up.Read(back)
				if err != nil {
					break
				}
				ctr.bytesIn.Add(int64(k))
				if _, err := pc.WriteTo(back[:k], client); errors.Is(err, net.ErrClosed) {
					break
				}
			}
			mu.Lock()
			if cur, ok := sessions[key]; ok && cur.up == up {
				delete(sessions, key)
			}
			mu.Unlock()
			up.Close()
		}()
	}
}
