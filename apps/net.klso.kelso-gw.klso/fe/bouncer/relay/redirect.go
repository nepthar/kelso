package relay

import (
	"bufio"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"time"

	"github.com/nepthar/kelso/bouncer/internal/visit"
)

func (r *Relay) redirect(v *visitor) {
	v.SetDeadline(time.Now().Add(5 * time.Second))
	req, err := http.ReadRequest(bufio.NewReader(io.LimitReader(v, 4096)))
	if err != nil {
		r.finish(v, visit.NoHostname)
		return
	}
	host := req.Host
	if h, _, err := net.SplitHostPort(host); err == nil {
		host = h
	}
	host = strings.ToLower(host)
	r.mu.Lock()
	v.Name = host // for the log; add reads names under the lock
	r.mu.Unlock()
	why := visit.Route(visit.Visitor{IP: v.IP, Name: host}, r.currentState(), false)
	if why != (visit.Reason{}) {
		fmt.Fprint(v, "HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
		r.finish(v, why)
		return
	}
	target := req.URL.RequestURI()
	if !strings.HasPrefix(target, "/") {
		target = "/"
	}
	fmt.Fprintf(v, "HTTP/1.1 308 Permanent Redirect\r\nLocation: https://%s%s\r\nConnection: close\r\n\r\n", host, target)
	r.finish(v, visit.Reason{})
}
