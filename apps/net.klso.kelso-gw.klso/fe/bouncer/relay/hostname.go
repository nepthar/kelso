package relay

import (
	"bytes"
	"crypto/tls"
	"errors"
	"io"
	"net"
	"strings"

	"github.com/nepthar/kelso/bouncer/tunnel"
)

const helloLimit = 16 << 10

// TLS alerts must never reach the visitor. Only Read can reach the wire.
type helloReader struct {
	net.Conn
	input io.Reader
	name  string
}

func (h *helloReader) Read(b []byte) (int, error) { return h.input.Read(b) }

func (*helloReader) Write([]byte) (int, error) { return 0, io.ErrClosedPipe }

var stopAfterHello = errors.New("stop after ClientHello")

var helloConfig = &tls.Config{
	GetConfigForClient: func(info *tls.ClientHelloInfo) (*tls.Config, error) {
		if tunnel.ValidHostname(info.ServerName) {
			info.Conn.(*helloReader).name = strings.ToLower(info.ServerName)
		}
		return nil, stopAfterHello
	},
}

func hostname(r io.Reader) (string, []byte) {
	var hello bytes.Buffer
	h := &helloReader{input: io.TeeReader(io.LimitReader(r, helloLimit), &hello)}
	_ = tls.Server(h, helloConfig).Handshake()
	return h.name, hello.Bytes()
}
