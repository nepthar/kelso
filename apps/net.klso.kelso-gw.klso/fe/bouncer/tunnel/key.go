package tunnel

import (
	"crypto/hmac"
	"crypto/sha256"
	"crypto/tls"
	"errors"
	"io"

	"github.com/quic-go/quic-go"
)

// After the QUIC handshake, before anything else on the control stream, the
// home sends its Proof and the relay answers with its own only if the home's
// was right. The home goes first so that no stranger can collect a relay's
// proof to guess a weak key offline.
const (
	HomeSide  = "client"
	RelaySide = "relay"
	ProofSize = sha256.Size
	MinKeyLen = 32

	// KeyRefused is the code a side closes the connection with when the
	// other's proof was wrong.
	KeyRefused quic.ApplicationErrorCode = 2
)

const exporterLabel = "EXPORTER-bouncer-auth-v1"

var errShortKey = errors.New("the key must be at least 32 characters; make one with: openssl rand -hex 32")

// CheckKey refuses a key too short to share between a relay and its homes.
func CheckKey(key string) error {
	if len(key) < MinKeyLen {
		return errShortKey
	}
	return nil
}

// Proof shows that side knows key, bound to this one TLS session so that a
// man in the middle cannot pass it on.
func Proof(key, side string, state tls.ConnectionState) ([]byte, error) {
	ekm, err := state.ExportKeyingMaterial(exporterLabel, nil, 32)
	if err != nil {
		return nil, err
	}
	m := hmac.New(sha256.New, []byte(key))
	m.Write([]byte(side))
	m.Write([]byte{0})
	m.Write(ekm)
	return m.Sum(nil), nil
}

func Authenticate(q *quic.Conn, s *quic.Stream, key, side string) error {
	state := q.ConnectionState().TLS
	send := func() error {
		b, err := Proof(key, side, state)
		if err != nil {
			return err
		}
		_, err = s.Write(b)
		return err
	}
	peer := HomeSide
	if side == HomeSide {
		peer = RelaySide
		if err := send(); err != nil {
			return err
		}
	}
	want, err := Proof(key, peer, state)
	if err != nil {
		return err
	}
	var got [ProofSize]byte
	if _, err := io.ReadFull(s, got[:]); err != nil {
		return err
	}
	if !hmac.Equal(got[:], want) {
		return errKeyRefused
	}
	if side == RelaySide {
		return send()
	}
	return nil
}

var errKeyRefused = errors.New("the relay refused the key, check that both keys match")
