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
}

func (h helloReader) Read(b []byte) (int, error) { return h.input.Read(b) }

func (helloReader) Write([]byte) (int, error) { return 0, io.ErrClosedPipe }

func hostname(r io.Reader) (string, []byte) {
	var hello bytes.Buffer
	var name string
	h := helloReader{input: io.TeeReader(io.LimitReader(r, helloLimit), &hello)}
	server := tls.Server(h, &tls.Config{GetConfigForClient: func(info *tls.ClientHelloInfo) (*tls.Config, error) {
		if tunnel.ValidHostname(info.ServerName) {
			name = strings.ToLower(info.ServerName)
		}
		return nil, errors.New("stop after ClientHello")
	}})
	_ = server.Handshake()
	return name, hello.Bytes()
}
