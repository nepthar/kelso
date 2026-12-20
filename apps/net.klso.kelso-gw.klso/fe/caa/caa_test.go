package caa

import (
	"context"
	"net"
	"strings"
	"testing"
	"time"

	"github.com/miekg/dns"
	"github.com/nepthar/kelso/apps/kelso-gw/fe/testkit"
)

const acct = "https://acme-v02.api.letsencrypt.org/acme/acct/42"

type zone map[string]answer

type answer struct {
	rcode     int
	records   []string // "0 issue \"...\""
	raw       []string // full zone RRs (CNAME, DNAME, mismatched CAA owner)
	truncated bool     // over UDP
}

func serveZone(t *testing.T, z zone, withTCP bool) *Resolver {
	t.Helper()
	handler := dns.HandlerFunc(func(w dns.ResponseWriter, req *dns.Msg) {
		m := new(dns.Msg)
		m.SetReply(req)
		q := req.Question[0]
		a, ok := z[strings.TrimSuffix(q.Name, ".")]
		switch {
		case !ok:
			m.Rcode = dns.RcodeNameError
		case a.truncated && w.LocalAddr().Network() == "udp":
			m.Truncated = true
		default:
			m.Rcode = a.rcode
			for _, rec := range a.records {
				rr, err := dns.NewRR(q.Name + " 300 IN CAA " + rec)
				if err != nil {
					t.Errorf("bad test record %q: %v", rec, err)
				}
				m.Answer = append(m.Answer, rr)
			}
			for _, rec := range a.raw {
				rr, err := dns.NewRR(rec)
				if err != nil {
					t.Errorf("bad raw test record %q: %v", rec, err)
				}
				m.Answer = append(m.Answer, rr)
			}
		}
		_ = w.WriteMsg(m)
	})

	return &Resolver{Servers: []string{testkit.ServeDNS(t, handler, withTCP)}, Timeout: time.Second}
}

func good(extra ...string) string {
	return `"` + strings.Join(append([]string{"letsencrypt.org; validationmethods=dns-01; accounturi=" + acct}, extra...), "") + `"`
}

func TestCheck(t *testing.T) {
	ok := answer{records: []string{"0 issue " + good()}}
	z := zone{
		"ok.test":                {records: []string{"0 issue " + good(), `0 iodef "mailto:a@ok.test"`}},
		"deep.sub.climb.test":    {}, // NOERROR, no CAA
		"climb.test":             ok,
		"x.stop.test":            {records: []string{`0 issue "letsencrypt.org"`}},
		"stop.test":              ok,
		"nomethods.test":         {records: []string{`0 issue "letsencrypt.org; accounturi=` + acct + `"`}},
		"http.test":              {records: []string{`0 issue "letsencrypt.org; validationmethods=dns-01,http-01; accounturi=` + acct + `"`}},
		"otheracct.test":         {records: []string{`0 issue "letsencrypt.org; validationmethods=dns-01; accounturi=https://x/acct/1"`}},
		"nobody.test":            {records: []string{`0 issue ";"`}},
		"twoca.test":             {records: []string{"0 issue " + good(), `0 issue "pki.goog; validationmethods=dns-01; accounturi=` + acct + `"`}},
		"twoca-open.test":        {records: []string{"0 issue " + good(), `0 issue "pki.goog"`}},
		"wildonly.test":          {records: []string{"0 issuewild " + good()}},
		"wild.test":              {records: []string{`0 issue ";"`, "0 issuewild " + good()}},
		"wildbad.test":           {records: []string{"0 issue " + good(), `0 issuewild "letsencrypt.org"`}},
		"wildopenissue.test":     {records: []string{`0 issue "pki.goog"`, "0 issuewild " + good()}},
		"wildnoissuer.test":      {records: []string{"0 issue " + good(), `0 issuewild ";"`}},
		"dupmethods.test":        {records: []string{`0 issue "letsencrypt.org; validationmethods=http-01; validationmethods=dns-01; accounturi=` + acct + `"`}},
		"dupaccount.test":        {records: []string{`0 issue "letsencrypt.org; accounturi=https://x/acct/9; accounturi=` + acct + `; validationmethods=dns-01"`}},
		"uppertags.test":         {records: []string{`0 issue "letsencrypt.org; ValidationMethods=dns-01; AccountURI=` + acct + `"`}},
		"servfail.test":          {rcode: dns.RcodeServerFailure},
		"critical.test":          {records: []string{"0 issue " + good(), `128 tbs "x"`}},
		"malformed.test":         {records: []string{`0 issue "letsencrypt.org; dns-01"`}},
		"truncated.test":         {truncated: true, records: []string{"0 issue " + good()}},
		"truncatedbad.test":      {truncated: true, records: []string{`0 issue "letsencrypt.org"`}},
		"sub.servfailclimb.test": {},
		"servfailclimb.test":     {rcode: dns.RcodeServerFailure},
		"cname.ok.test":          {raw: []string{"cname.ok.test. 300 IN CNAME relay.evil.test."}},
		"dangling.ok.test":       {rcode: dns.RcodeNameError, raw: []string{"dangling.ok.test. 300 IN CNAME missing.evil.test."}},
		"dname.ok.test":          {raw: []string{"dname.ok.test. 300 IN DNAME evil.test."}},
		"wrongowner.test":        {raw: []string{"other.test. 300 IN CAA 0 issue " + good()}},
		"space-method.test":      {records: []string{`0 issue "letsencrypt.org; validationmethods=dns-01, dns-01; accounturi=` + acct + `"`}},
	}
	r := serveZone(t, z, true)

	cases := []struct {
		name, issuer, account string
		wantErr               string // substring; empty means success
	}{
		{"ok.test", "letsencrypt.org", acct, ""},
		{"a.ok.test", "letsencrypt.org", acct, ""},
		{"deep.sub.climb.test", "letsencrypt.org", acct, ""},
		{"x.stop.test", "letsencrypt.org", acct, `change x.stop.test. CAA 0 issue "letsencrypt.org" to x.stop.test. CAA 0 issue "letsencrypt.org; validationmethods=dns-01; accounturi=` + acct + `"`},
		{"none.test", "letsencrypt.org", acct, `add none.test. CAA 0 issue "letsencrypt.org; validationmethods=dns-01; accounturi=` + acct + `"`},
		{"*.none.test", "letsencrypt.org", "", `add none.test. CAA 0 issue "letsencrypt.org; validationmethods=dns-01; accounturi=<your ACME account URI>"`},
		{"none.test", "", "", `add none.test. CAA 0 issue "<your CA, e.g. letsencrypt.org>; validationmethods=dns-01; accounturi=<your ACME account URI>"`},
		{"nomethods.test", "letsencrypt.org", acct, "without dns-01"},
		{"http.test", "letsencrypt.org", acct, "without dns-01"},
		{"http.test", "", "", "without dns-01"},
		{"otheracct.test", "letsencrypt.org", acct, "to an account other than " + acct},
		{"otheracct.test", "", "", ""},
		{"nobody.test", "", "", ""},
		{"nobody.test", "letsencrypt.org", acct, "does not let letsencrypt.org issue"},
		{"twoca.test", "letsencrypt.org", acct, `only letsencrypt.org is trusted to enforce validationmethods and accounturi; remove twoca.test. CAA 0 issue "pki.goog;`},
		{"twoca.test", "", acct, ""},
		{"dupmethods.test", "letsencrypt.org", acct, `"validationmethods" appears twice`},
		{"dupaccount.test", "letsencrypt.org", acct, `"accounturi" appears twice`},
		{"uppertags.test", "letsencrypt.org", acct, `"ValidationMethods" must be lowercase`},
		{"twoca-open.test", "letsencrypt.org", acct, "lets pki.goog issue"},
		{"*.wildonly.test", "letsencrypt.org", acct, `no "issue" property`},
		{"*.wild.test", "letsencrypt.org", acct, ""},
		{"a.wild.test", "letsencrypt.org", acct, "does not let letsencrypt.org issue"},
		{"*.wildbad.test", "letsencrypt.org", acct, `change wildbad.test. CAA 0 issuewild "letsencrypt.org"`},
		{"a.wildbad.test", "letsencrypt.org", acct, ""},
		{"*.wildopenissue.test", "letsencrypt.org", acct, "lets pki.goog issue"},
		{"*.wildnoissuer.test", "letsencrypt.org", acct, `add wildnoissuer.test. CAA 0 issuewild`},
		{"a.wildnoissuer.test", "letsencrypt.org", acct, ""},
		{"servfail.test", "letsencrypt.org", acct, "answered SERVFAIL"},
		{"sub.servfailclimb.test", "letsencrypt.org", acct, "answered SERVFAIL"},
		{"critical.test", "letsencrypt.org", acct, "unknown critical property"},
		{"critical.test", "", "", "unknown critical property"},
		{"cname.ok.test", "letsencrypt.org", acct, "is a CNAME to relay.evil.test"},
		{"dangling.ok.test", "letsencrypt.org", acct, "is a CNAME to missing.evil.test"},
		{"dname.ok.test", "letsencrypt.org", acct, "is under a DNAME to evil.test"},
		{"wrongowner.test", "letsencrypt.org", acct, "has no CAA record"},
		{"space-method.test", "letsencrypt.org", acct, "without dns-01"},
		{"malformed.test", "letsencrypt.org", acct, "cannot read"},
		{"truncated.test", "letsencrypt.org", acct, ""},
		{"truncatedbad.test", "letsencrypt.org", acct, "without dns-01"},
	}
	for _, tc := range cases {
		err := Check(context.Background(), r, tc.name, tc.issuer, tc.account)
		switch {
		case tc.wantErr == "" && err != nil:
			t.Errorf("Check(%q, %q, %q): %v", tc.name, tc.issuer, tc.account, err)
		case tc.wantErr != "" && (err == nil || !strings.Contains(err.Error(), tc.wantErr)):
			t.Errorf("Check(%q, %q, %q) = %v, want an error containing %q", tc.name, tc.issuer, tc.account, err, tc.wantErr)
		}
	}
}

func TestRecordPasses(t *testing.T) {
	rec := Record("example.test", "letsencrypt.org", acct)
	value := strings.TrimPrefix(rec, "example.test. CAA ")
	r := serveZone(t, zone{"example.test": {records: []string{value}}}, false)
	for _, name := range []string{"example.test", "*.example.test", "a.b.example.test"} {
		if err := Check(context.Background(), r, name, "letsencrypt.org", acct); err != nil {
			t.Errorf("%s with %s: %v", name, rec, err)
		}
	}
}

func TestCheckFailsClosed(t *testing.T) {
	udpOnly := serveZone(t, zone{"truncated.test": {truncated: true, records: []string{"0 issue " + good()}}}, false)
	if err := Check(context.Background(), udpOnly, "truncated.test", "letsencrypt.org", acct); err == nil || !strings.Contains(err.Error(), "truncated and TCP failed") {
		t.Errorf("truncated answer without TCP: got %v", err)
	}

	pc, err := net.ListenPacket("udp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer pc.Close()
	silent := &Resolver{Servers: []string{pc.LocalAddr().String()}, Timeout: 100 * time.Millisecond}
	err = Check(context.Background(), silent, "timeout.test", "letsencrypt.org", acct)
	if err == nil || !strings.Contains(err.Error(), "CAA lookup for timeout.test failed") || !Unknown(err) {
		t.Errorf("timeout: got %v", err)
	}
	none := serveZone(t, zone{}, false)
	if err := Check(context.Background(), none, "bare.test", "letsencrypt.org", acct); err == nil || Unknown(err) {
		t.Errorf("no record is a wrong answer, not an unknown one: %v", err)
	}
}

func TestLookupIP(t *testing.T) {
	r := serveZone(t, zone{
		"alias.test": {raw: []string{"alias.test. 60 IN CNAME relay.test.", "relay.test. 60 IN A 192.0.2.1"}},
		"relay.test": {raw: []string{"relay.test. 60 IN A 192.0.2.1", "other.test. 60 IN A 192.0.2.2", "relay.test. 60 IN AAAA 2001:db8::1"}},
	}, false)
	if ips, err := r.LookupIP(t.Context(), "alias.test"); len(ips) != 0 || err == nil || !strings.Contains(err.Error(), "alias.test is a CNAME to relay.test") {
		t.Fatalf("alias: %v, %v", ips, err)
	}
	if ips, err := r.LookupIP(t.Context(), "relay.test"); err != nil || len(ips) != 2 || ips[0].String() != "192.0.2.1" || ips[1].String() != "2001:db8::1" {
		t.Fatalf("addresses: %v, %v", ips, err)
	}
	// What is shown to the operator follows an alias, as a visitor would.
	if ips, err := r.Addresses(t.Context(), "alias.test"); err != nil || len(ips) == 0 || ips[0].String() != "192.0.2.1" {
		t.Fatalf("alias, for showing: %v, %v", ips, err)
	}
}
