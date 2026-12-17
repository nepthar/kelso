// Package tunnel is the home side of Bouncer: it connects out to a relay,
// registers names and filters, and hands out visitor connections. The
// standalone agent and the Kelso gateway both use Client.
package tunnel

import (
	"cmp"
	"context"
	"crypto/hmac"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"math/rand/v2"
	"net"
	"net/netip"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nepthar/kelso/bouncer/proxyproto"
	"github.com/nepthar/kelso/bouncer/sni"
	"github.com/quic-go/quic-go"
)

const (
	KeepAlive   = 10 * time.Second
	MaxIdle     = 30 * time.Second
	maxVisitors = 1024 // streams in flight per tunnel
	maxBackoff  = 30 * time.Second
	answerWait  = 2 * time.Minute
	caaChecks   = 8 // concurrent CAA checks
)

// A refused name is checked again every caaRecheck, so a fixed record takes
// effect soon. A name that passed is checked again after caaPassed: rarely, as
// a failed lookup refuses it. Tests shorten both.
var (
	caaRecheck = time.Minute
	caaPassed  = time.Hour
)

const DefaultPort = "43010"

// Config describes one tunnel.
type Config struct {
	Relay    string                                              // host:port of the relay's QUIC listener
	LookupIP func(context.Context, string) ([]netip.Addr, error) // nil uses the system resolver
	Key      string                                              // shared with the relay; see CheckKey

	// Certificate is called on every dial, so a renewed certificate is used.
	// Call CertificateChanged after renewing.
	Certificate func(context.Context) (*tls.Certificate, error)

	Names   []string
	Filters []Filter

	// CheckCAA runs for each new name before it is registered. A name it
	// refuses is not sent, and is checked again before each dial and every
	// minute; one that passed is checked again every hour, and withdrawn if
	// refused. Use caa.Check, or a function returning nil to opt out.
	CheckCAA func(ctx context.Context, name string) error

	// Dropped, if set, is told how many more visitors a filter has dropped,
	// each time the relay reports. Unlike Status.Counters, which start again
	// with each tunnel, these add up. Calls can overlap while a renewal runs
	// two tunnels.
	Dropped func(filterID string, n uint64)

	Logger *log.Logger
}

// Status is a snapshot of a tunnel.
type Status struct {
	Connected       bool
	ConnectedSince  time.Time
	Error           string // the last problem, in plain English; empty when healthy
	Revision        uint64 // the latest names and filters sent
	AppliedRevision uint64 // the latest the relay applied
	Names           []NameState
	Counters        Counters
	ClosedUntil     time.Time // the relay is flooded and takes no new visitors until then
}

// Client is a net.Listener for visitor connections arriving through a relay.
// A connection's RemoteAddr is the visitor address the relay observed and
// reported in a PROXY v2 header: it is only as trustworthy as the relay, and
// a relayed visitor is never local even when the address looks so.
type Client struct {
	cfg  Config
	log  *log.Logger
	addr net.Addr

	conns       chan net.Conn
	closed      chan struct{}
	closeOnce   sync.Once
	certChanged chan struct{}
	revision    atomic.Uint64
	sessions    atomic.Uint64

	mu        sync.Mutex
	changed   chan struct{} // closed and replaced when names or filters change
	names     []string
	filters   []timedFilter
	filterGen uint64
	caa       map[string]caaResult
	current   uint64 // the session whose replies Status shows
	status    Status
}

type caaResult struct {
	refusal string // "" if the name passed
	at      time.Time
}

type timedFilter struct {
	Filter
	deadline time.Time
}

func New(cfg Config) (*Client, error) {
	if cfg.Relay == "" {
		return nil, errors.New("a relay address (host:port) is required")
	}
	if _, _, err := net.SplitHostPort(cfg.Relay); err != nil {
		return nil, fmt.Errorf("relay address %q is not host:port", cfg.Relay)
	}
	if cfg.Certificate == nil {
		return nil, errors.New("a Certificate function is required")
	}
	if cfg.CheckCAA == nil {
		return nil, errors.New("a CheckCAA function is required; pass one returning nil to skip CAA checks")
	}
	if err := CheckKey(cfg.Key); err != nil {
		return nil, err
	}
	c := &Client{
		cfg:         cfg,
		log:         cfg.Logger,
		addr:        relayAddr(cfg.Relay),
		conns:       make(chan net.Conn),
		closed:      make(chan struct{}),
		certChanged: make(chan struct{}, 1),
		changed:     make(chan struct{}),
		caa:         map[string]caaResult{},
	}
	if c.log == nil {
		c.log = log.Default()
	}
	if err := c.Set(cfg.Names, cfg.Filters); err != nil {
		return nil, err
	}
	return c, nil
}

// Set replaces the names to register and the filters, without redialing.
// ExpiresIn counts from now; after a reconnect the relay gets the time that
// remains.
func (c *Client) Set(names []string, filters []Filter) error {
	norm := make([]string, 0, len(names))
	for _, n := range names {
		if n = sni.Normalize(n); !slices.Contains(norm, n) {
			norm = append(norm, n)
		}
	}
	if err := (&Registration{Names: norm, Filters: filters}).Validate(); err != nil {
		return err
	}
	now := time.Now()
	timed := make([]timedFilter, len(filters))
	for i, f := range filters {
		f.CIDRs = slices.Clone(f.CIDRs)
		f.Names = slices.Clone(f.Names)
		timed[i] = timedFilter{Filter: f}
		if f.ExpiresIn > 0 {
			timed[i].deadline = now.Add(time.Duration(f.ExpiresIn) * time.Second)
		}
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.names = norm
	maps.DeleteFunc(c.caa, func(n string, _ caaResult) bool { return !slices.Contains(norm, n) })
	prev := map[string]NameState{}
	for _, ns := range c.status.Names {
		prev[ns.Name] = ns
	}
	c.status.Names = nil
	for _, n := range norm {
		ns, ok := prev[n]
		if !ok {
			ns = NameState{Name: n, State: Pending}
		}
		c.status.Names = append(c.status.Names, ns)
	}
	c.filters = timed
	c.filterGen++
	c.changedLocked()
	return nil
}

func (c *Client) changedLocked() {
	close(c.changed)
	c.changed = make(chan struct{})
}

// CertificateChanged makes the client dial again with a fresh Certificate.
// The current tunnel keeps carrying its visitors until the new one is
// registered, then closes once they have finished.
func (c *Client) CertificateChanged() { signal(c.certChanged) }

func (c *Client) Status() Status {
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.status
	s.Names = slices.Clone(s.Names)
	s.Counters.Filtered = maps.Clone(s.Counters.Filtered)
	return s
}

func (c *Client) Accept() (net.Conn, error) {
	select {
	case conn := <-c.conns:
		return conn, nil
	case <-c.closed:
		return nil, net.ErrClosed
	}
}

// Close stops Accept and Run.
func (c *Client) Close() error {
	c.closeOnce.Do(func() { close(c.closed) })
	return nil
}

func (c *Client) Addr() net.Addr { return c.addr }

type relayAddr string

func (a relayAddr) Network() string { return "bouncer" }
func (a relayAddr) String() string  { return string(a) }

// Run keeps a tunnel open, reconnecting with jittered backoff, until ctx ends
// or Close is called.
func (c *Client) Run(ctx context.Context) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	defer c.Close()
	go func() {
		select {
		case <-c.closed:
			cancel()
		case <-ctx.Done():
		}
	}()

	failures := 0
	for {
		s, err := c.connect(ctx)
		if err == nil {
			err = c.serve(ctx, s)
			if time.Since(s.since) > maxBackoff {
				failures = 0
			}
		}
		if ctx.Err() != nil {
			return nil
		}
		delay := backoff(failures)
		failures++
		c.disconnected(err, delay)
		select {
		case <-ctx.Done():
			return nil
		case <-time.After(delay):
		}
	}
}

func backoff(failures int) time.Duration {
	d := min(time.Second<<min(failures, 6), maxBackoff)
	return d/2 + rand.N(d/2)
}

func signal(ch chan struct{}) {
	select {
	case ch <- struct{}{}:
	default:
	}
}

func (c *Client) serve(ctx context.Context, s *session) error {
	var retry <-chan time.Time
	failures := 0
	for {
		select {
		case <-ctx.Done():
			s.close(errors.New("the client stopped"))
			return nil
		case <-s.done:
			return s.err
		case <-c.certChanged:
		case <-retry:
		}
		next, err := c.connect(ctx)
		if err != nil {
			retry = time.After(backoff(failures))
			failures++
			c.setError(fmt.Sprintf("could not open a tunnel with the renewed certificate, still using the old one: %v", err))
			continue
		}
		retry, failures = nil, 0
		go s.drain(ctx)
		s = next
	}
}

func (c *Client) disconnected(err error, delay time.Duration) {
	msg := err.Error()
	c.log.Printf("tunnel to %s down: %s; retrying in %s", c.cfg.Relay, msg, delay.Round(100*time.Millisecond))
	c.mu.Lock()
	defer c.mu.Unlock()
	c.status.Connected = false
	c.status.Error = msg
	for i, ns := range c.status.Names {
		if ns.State != Refused { // the reason still says what to fix
			c.status.Names[i] = NameState{Name: ns.Name, State: Pending, Reason: "not connected to the relay"}
		}
	}
}

func (c *Client) setError(msg string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if msg != c.status.Error { // a relay away for days is one line, not one per try
		c.log.Print(msg)
	}
	c.status.Error = msg
}

// checkCAA runs CheckCAA for names without a result yet.
func (c *Client) checkCAA(ctx context.Context) {
	c.mu.Lock()
	var missing []string
	for _, n := range c.names {
		if _, ok := c.caa[n]; !ok {
			missing = append(missing, n)
		}
	}
	c.mu.Unlock()

	results := make([]string, len(missing))
	var wg sync.WaitGroup
	sem := make(chan struct{}, caaChecks)
	for i, n := range missing {
		wg.Go(func() {
			sem <- struct{}{}
			defer func() { <-sem }()
			cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
			defer cancel()
			if err := c.cfg.CheckCAA(cctx, n); err != nil {
				results[i] = err.Error()
			}
		})
	}
	wg.Wait()

	c.mu.Lock()
	defer c.mu.Unlock()
	for i, n := range missing {
		if !slices.Contains(c.names, n) {
			continue
		}
		c.caa[n] = caaResult{refusal: results[i], at: time.Now()}
		if results[i] != "" {
			c.setNameLocked(NameState{Name: n, State: Refused, Reason: results[i]})
		}
	}
}

// forgetCAA makes the next checkCAA check refused names and old passes again.
func (c *Client) forgetCAA() {
	c.mu.Lock()
	defer c.mu.Unlock()
	maps.DeleteFunc(c.caa, func(_ string, r caaResult) bool { return r.refusal != "" || time.Since(r.at) >= caaPassed })
}

func (c *Client) setNameLocked(ns NameState) {
	for i, old := range c.status.Names {
		if old.Name == ns.Name {
			if ns != old {
				c.log.Printf("%s: %s%s", ns.Name, ns.State, suffix(ns.Reason))
			}
			c.status.Names[i] = ns
		}
	}
}

// registration is the next message without its revision: names that passed
// CAA, filters with the time they have left, whether any name still awaits
// its CAA check, and a channel closed on the next change.
func (c *Client) registration() (reg Registration, filterGen uint64, unchecked bool, changed <-chan struct{}) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, n := range c.names {
		switch checked, ok := c.caa[n]; {
		case !ok:
			unchecked = true
		case checked.refusal == "":
			reg.Names = append(reg.Names, n)
		}
	}
	now := time.Now()
	for _, f := range c.filters {
		if !f.deadline.IsZero() {
			left := f.deadline.Sub(now)
			if left <= 0 {
				continue
			}
			f.ExpiresIn = int64((left + time.Second - 1) / time.Second)
		}
		reg.Filters = append(reg.Filters, f.Filter)
	}
	return reg, c.filterGen, unchecked, c.changed
}

// applyReply records a reply in Status. The first status from a newer
// session makes it the one Status shows, so an older tunnel being replaced
// can't overwrite it.
func (c *Client) applyReply(s *session, r Reply) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if s.id < c.current || s.id > c.current && r.Type != ReplyStatus && r.Type != ReplyRefused {
		return
	}
	if s.id > c.current {
		c.current = s.id
		c.status.Revision = s.sent
		c.status.ClosedUntil = time.Time{}
		if r.Type == ReplyRefused {
			c.status.AppliedRevision = 0
		}
	}
	switch r.Type {
	case ReplyStatus:
		c.status.AppliedRevision = r.Revision
		c.status.Error = ""
		for _, ns := range r.Names {
			c.setNameLocked(ns)
		}
		for n, checked := range c.caa {
			if checked.refusal != "" {
				c.setNameLocked(NameState{Name: n, State: Refused, Reason: checked.refusal})
			}
		}
	case ReplyRefused:
		c.status.Error = fmt.Sprintf("the relay refused revision %d: %s", r.Revision, r.Error)
		c.log.Print(c.status.Error)
	case ReplyCounters:
		if r.Counters != nil {
			c.status.Counters = *r.Counters
		}
	case ReplyClosed:
		c.status.ClosedUntil = time.Now().Add(time.Duration(r.ClosedFor) * time.Second)
		c.log.Printf("the relay is flooded and takes no new visitors for %d seconds", r.ClosedFor)
	}
}

func suffix(reason string) string {
	if reason == "" {
		return ""
	}
	return ": " + reason
}

type session struct {
	c       *Client
	id      uint64
	sent    uint64            // the last revision written, guarded by c.mu
	dropped map[string]uint64 // by filter, as last reported; readLoop's
	conn    *quic.Conn
	tr      *quic.Transport
	control *quic.Stream
	since   time.Time

	ready     chan struct{}
	readyOnce sync.Once
	draining  chan struct{}
	drainOnce sync.Once
	done      chan struct{}
	closeOnce sync.Once
	err       error
	active    atomic.Int64
	refused   atomic.Bool // the relay's last status refuses a name sent
}

func (c *Client) connect(ctx context.Context) (*session, error) {
	// Before dialing: the relay closes a tunnel that registers nothing soon,
	// so a tunnel with only refused names never lives to the session's recheck.
	c.forgetCAA()
	c.checkCAA(ctx)
	cert, err := c.cfg.Certificate(ctx)
	if err != nil {
		return nil, fmt.Errorf("no certificate to present to the relay: %w", err)
	}
	conn, tr, err := c.dial(ctx, cert)
	if err != nil {
		return nil, describe(err)
	}
	s := &session{
		c: c, id: c.sessions.Add(1), conn: conn, tr: tr, since: time.Now(),
		ready: make(chan struct{}), draining: make(chan struct{}), done: make(chan struct{}),
	}
	openCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	s.control, err = conn.OpenStreamSync(openCtx)
	cancel()
	if err != nil {
		s.close(err)
		return nil, fmt.Errorf("could not open the control stream: %w", describe(err))
	}
	if err := s.authenticate(); err != nil {
		s.close(err)
		return nil, err
	}
	go s.readLoop()
	go s.writeLoop(ctx)
	go s.acceptLoop()

	select {
	case <-s.ready:
	case <-s.done:
		return nil, s.err
	case <-ctx.Done():
		s.close(ctx.Err())
		return nil, ctx.Err()
	case <-time.After(answerWait):
		err := fmt.Errorf("the relay did not answer the registration within %s", answerWait)
		s.close(err)
		return nil, err
	}

	c.log.Printf("tunnel to %s up", c.cfg.Relay)
	c.mu.Lock()
	c.status.Connected = true
	c.status.ConnectedSince = s.since
	c.mu.Unlock()
	return s, nil
}

func (c *Client) dial(ctx context.Context, cert *tls.Certificate) (*quic.Conn, *quic.Transport, error) {
	host, portStr, err := net.SplitHostPort(c.cfg.Relay)
	if err != nil {
		return nil, nil, fmt.Errorf("invalid relay address %s: %w", c.cfg.Relay, err)
	}
	port, err := strconv.Atoi(portStr)
	if err != nil {
		return nil, nil, fmt.Errorf("invalid relay port %s: %w", c.cfg.Relay, err)
	}
	tlsConf := &tls.Config{
		MinVersion:   tls.VersionTLS13,
		NextProtos:   []string{ALPN},
		Certificates: []tls.Certificate{*cert},
		// The relay proves itself with the key instead; see authenticate.
		InsecureSkipVerify: true,
	}

	lookupCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	var ips []netip.Addr
	if c.cfg.LookupIP != nil {
		ips, err = c.cfg.LookupIP(lookupCtx, host)
	} else {
		ips, err = net.DefaultResolver.LookupNetIP(lookupCtx, "ip", host)
	}
	cancel()
	if err != nil || len(ips) == 0 {
		if err == nil {
			err = errors.New("no addresses returned")
		}
		return nil, nil, fmt.Errorf("cannot resolve relay %s: %w", c.cfg.Relay, err)
	}
	// IPv4 first: a home whose IPv6 is broken may still sort IPv6 first, and a
	// silent address costs a whole handshake timeout.
	slices.SortStableFunc(ips, func(a, b netip.Addr) int { return cmp.Compare(a.Unmap().BitLen(), b.Unmap().BitLen()) })
	var lastErr error
	for _, ip := range ips {
		ip = ip.Unmap()
		network := "udp4"
		if ip.Is6() {
			network = "udp6"
		}
		udp, err := net.ListenUDP(network, nil)
		if err != nil {
			lastErr = err
			continue
		}
		tr := &quic.Transport{Conn: udp}
		udpAddr := &net.UDPAddr{IP: ip.AsSlice(), Port: port, Zone: ip.Zone()}
		dialCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
		conn, err := tr.Dial(dialCtx, udpAddr, tlsConf, QUICConfig(maxVisitors))
		cancel()
		if err == nil {
			return conn, tr, nil
		}
		closeTransport(tr)
		if ctx.Err() != nil {
			return nil, nil, ctx.Err()
		}
		lastErr = err
	}
	return nil, nil, lastErr
}

const (
	streamWindow     = 512 << 10
	StreamsPerWindow = 64
	connectionWindow = StreamsPerWindow * streamWindow
)

// QUICConfig is how both ends of a tunnel run it, accepting up to streams
// streams. A visitor that stops reading leaves its stream's window unread and
// counted against the connection's, so the connection's window holds 64
// streams' worth: more than the relay lets one address open. It is also the
// most memory such visitors can make the relay hold for one tunnel.
func QUICConfig(streams int64) *quic.Config {
	return &quic.Config{
		KeepAlivePeriod:                KeepAlive,
		MaxIdleTimeout:                 MaxIdle,
		MaxIncomingStreams:             streams,
		MaxIncomingUniStreams:          -1,
		MaxStreamReceiveWindow:         streamWindow,
		InitialConnectionReceiveWindow: connectionWindow,
		MaxConnectionReceiveWindow:     connectionWindow,
	}
}

var (
	errKeyRefused = errors.New("the relay refused the key; check that this home and the relay use the same key")
	errRelayProof = errors.New("the relay could not prove it knows the key; check that this home and the relay use the same key")
)

// alertNoApplicationProtocol is TLS alert 120 as a QUIC crypto error.
const alertNoApplicationProtocol quic.TransportErrorCode = 0x100 + 120

// describe turns QUIC errors into what an operator can act on.
func describe(err error) error {
	var app *quic.ApplicationError
	var idle *quic.IdleTimeoutError
	var hs *quic.HandshakeTimeoutError
	var te *quic.TransportError
	switch {
	case errors.As(err, &app) && app.Remote && app.ErrorCode == KeyRefused:
		return errKeyRefused
	case errors.As(err, &app) && app.Remote:
		return fmt.Errorf("the relay closed the tunnel: %s", app.ErrorMessage)
	case errors.As(err, &idle), errors.As(err, &hs):
		return errors.New("the relay stopped answering")
	case errors.As(err, &te) && te.ErrorCode == alertNoApplicationProtocol:
		return fmt.Errorf("the relay does not speak %s; run the same version of Bouncer at both ends", ALPN)
	case errors.As(err, &te) && te.ErrorCode.IsCryptoError():
		return fmt.Errorf("the TLS handshake with the relay failed: %v", err)
	}
	return err
}

// authenticate sends the home's proof and checks the relay's answer. Nothing
// else may be written before the answer checks out.
func (s *session) authenticate() error {
	state := s.conn.ConnectionState().TLS
	proof, err := Proof(s.c.cfg.Key, HomeSide, state)
	if err != nil {
		return err
	}
	want, err := Proof(s.c.cfg.Key, RelaySide, state)
	if err != nil {
		return err
	}
	_ = s.control.SetDeadline(time.Now().Add(10 * time.Second))
	defer func() { _ = s.control.SetDeadline(time.Time{}) }()
	if _, err := s.control.Write(proof); err != nil {
		return fmt.Errorf("could not send the key proof: %w", describe(err))
	}
	got := make([]byte, ProofSize)
	if _, err := io.ReadFull(s.control, got); err != nil {
		// A refusal sent right after the proof, such as of the certificate,
		// can overtake it.
		var app *quic.ApplicationError
		if errors.As(err, &app) && app.Remote {
			return describe(err)
		}
		return fmt.Errorf("the relay did not answer the key proof: %w", describe(err))
	}
	if !hmac.Equal(got, want) {
		_ = s.conn.CloseWithError(KeyRefused, "key refused")
		return errRelayProof
	}
	return nil
}

// closeTransport also closes the socket, which quic-go leaves to whoever made it.
func closeTransport(tr *quic.Transport) {
	_ = tr.Close()
	_ = tr.Conn.Close()
}

func (s *session) close(err error) {
	s.closeOnce.Do(func() {
		s.err = err
		_ = s.conn.CloseWithError(0, "home closed the tunnel")
		closeTransport(s.tr)
		close(s.done)
	})
}

// A draining tunnel still needs filter updates for its open visitors.
func (s *session) drain(ctx context.Context) {
	s.drainOnce.Do(func() { close(s.draining) })
	t := time.NewTicker(time.Second)
	defer t.Stop()
	for s.active.Load() > 0 {
		select {
		case <-ctx.Done():
			s.close(ctx.Err())
			return
		case <-s.done:
			return
		case <-t.C:
		}
	}
	s.close(errors.New("replaced by a newer tunnel"))
}

func (s *session) writeLoop(ctx context.Context) {
	var sentNames []string
	var sentGen uint64
	retry := false // the relay checks a name only when it is sent
	draining := s.draining
	recheck := time.NewTicker(caaRecheck)
	defer recheck.Stop()
	for first := true; ; first = false {
		if !first && draining != nil {
			s.c.checkCAA(ctx)
		}
		reg, gen, unchecked, changed := s.c.registration()
		if draining == nil {
			reg.Names = nil
			unchecked = false
		}
		if first || retry || gen != sentGen || !slices.Equal(reg.Names, sentNames) {
			if !s.send(reg) {
				return
			}
			sentNames, sentGen, retry = reg.Names, gen, false
		}
		if unchecked {
			continue
		}
		select {
		case <-s.done:
			return
		case <-draining:
			draining = nil
			recheck.Stop()
		case <-changed:
		case <-recheck.C:
			s.c.forgetCAA()
			retry = s.refused.Load()
		}
	}
}

func (s *session) send(reg Registration) bool {
	s.c.mu.Lock()
	reg.Revision = s.c.revision.Add(1)
	s.sent = reg.Revision
	if s.id == s.c.current {
		s.c.status.Revision = reg.Revision
	}
	s.c.mu.Unlock()
	_ = s.control.SetWriteDeadline(time.Now().Add(10 * time.Second))
	if err := WriteMessage(s.control, reg); err != nil {
		s.close(fmt.Errorf("could not send the registration to the relay: %w", describe(err)))
		return false
	}
	return true
}

func (s *session) readLoop() {
	r := NewMessageReader(s.control)
	for {
		var rep Reply
		if err := r.Read(&rep); err != nil {
			var bad *MalformedError
			if errors.As(err, &bad) {
				s.c.log.Printf("ignoring a message from the relay: %v", err)
				continue
			}
			s.close(describe(err))
			return
		}
		if rep.Type == ReplyStatus {
			s.refused.Store(slices.ContainsFunc(rep.Names, func(ns NameState) bool { return ns.State == Refused }))
		}
		if rep.Type == ReplyCounters && rep.Counters != nil {
			s.countDropped(rep.Counters.Filtered)
		}
		s.c.applyReply(s, rep)
		if rep.Type == ReplyStatus || rep.Type == ReplyRefused {
			s.readyOnce.Do(func() { close(s.ready) })
		}
	}
}

func (s *session) countDropped(now map[string]uint64) {
	for id, n := range now {
		last := s.dropped[id]
		if n < last {
			last = 0 // the filter was withdrawn and sent again
		}
		if n > last && s.c.cfg.Dropped != nil {
			s.c.cfg.Dropped(id, n-last)
		}
	}
	s.dropped = now
}

func (s *session) acceptLoop() {
	for {
		stream, err := s.conn.AcceptStream(context.Background())
		if err != nil {
			s.close(describe(err))
			return
		}
		s.active.Add(1)
		go s.deliver(stream)
	}
}

func (s *session) deliver(stream *quic.Stream) {
	_ = stream.SetReadDeadline(time.Now().Add(5 * time.Second))
	src, dst, _, err := proxyproto.Read(stream)
	_ = stream.SetReadDeadline(time.Time{})
	if err != nil {
		s.active.Add(-1)
		s.c.log.Printf("dropping a visitor stream from the relay: %v", err)
		stream.CancelRead(0)
		stream.CancelWrite(0)
		return
	}
	conn := NewStreamConn(stream, net.TCPAddrFromAddrPort(dst), net.TCPAddrFromAddrPort(src))
	conn.onClose = func() { s.active.Add(-1) }
	select {
	case s.c.conns <- conn:
	case <-s.c.closed:
		_ = conn.Close()
	case <-s.done:
		_ = conn.Close()
	}
}
