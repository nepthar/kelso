package relay

import (
	"bytes"
	"testing"
)

func FuzzHostname(f *testing.F) {
	f.Add([]byte("GET / HTTP/1.0"))
	f.Add([]byte{22, 3, 1, 0, 1, 1})
	f.Fuzz(func(t *testing.T, b []byte) {
		r := bytes.NewReader(b)
		_, got := hostname(r)
		if len(got) > helloLimit || !bytes.Equal(got, b[:len(b)-r.Len()]) {
			t.Fatal("lost or overread hello")
		}
	})
}
