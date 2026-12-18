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
	if !r.HasRoute(host) {
		fmt.Fprint(v, "HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
		r.finish(v, visit.Unknown)
		return
	}
	fmt.Fprintf(v, "HTTP/1.1 308 Permanent Redirect\r\nLocation: https://%s%s\r\nConnection: close\r\n\r\n", host, req.URL.RequestURI())
	r.finish(v, visit.Reason{})
}
