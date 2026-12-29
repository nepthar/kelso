package relay

import (
	"syscall"

	"golang.org/x/sys/unix"
)

// limitUnsent keeps a visitor that stops reading from filling kernel memory:
// Linux otherwise queues megabytes for each. It limits only bytes not yet
// sent, so a fast visitor far away is not slowed. Accepted connections inherit
// it from the listener.
func limitUnsent(_, _ string, c syscall.RawConn) error {
	var err error
	if cerr := c.Control(func(fd uintptr) {
		err = unix.SetsockoptInt(int(fd), unix.IPPROTO_TCP, unix.TCP_NOTSENT_LOWAT, 64<<10)
	}); cerr != nil {
		return cerr
	}
	return err
}
