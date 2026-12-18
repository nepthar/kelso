package tunnel

import (
	"bytes"
	"fmt"
	"net/netip"
	"reflect"
	"strings"
	"testing"
)

func TestState(t *testing.T) {
	for _, s := range []State{
		{Names: []string{"*.test"}},
		{Names: []string{"A.test"}},
		{Names: []string{"x", "x"}},
		{Names: []string{"a..b"}},
		{Names: make([]string, MaxNames+1)},
		{Filters: make([]Filter, MaxFilters+1)},
		{Filters: []Filter{{}}},
		{Filters: []Filter{{ID: "a"}, {ID: "a"}}},
		{Filters: []Filter{{ID: "a", CIDRs: []netip.Prefix{{}}}}},
	} {
		if s.Validate() == nil {
			t.Errorf("accepted %+v", s)
		}
	}
	var s State
	for i := range MaxNames {
		s.Names = append(s.Names, fmt.Sprintf("%02d%s", i, strings.Repeat("a", 61)+strings.Repeat("."+strings.Repeat("b", 62), 3)+"c"))
	}
	for i := range MaxFilters {
		f := Filter{ID: fmt.Sprintf("%062d%02d", 0, i), Names: s.Names}
		for range MaxCIDRs / MaxFilters {
			f.CIDRs = append(f.CIDRs, netip.MustParsePrefix("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff/128"))
		}
		s.Filters = append(s.Filters, f)
	}
	if err := s.Validate(); err != nil {
		t.Fatal(err)
	}
	var buf bytes.Buffer
	if err := WriteMessage(&buf, s); err != nil {
		t.Fatal(err)
	}
	t.Log(buf.Len())
	var got State
	if err := NewMessageReader(&buf).Read(&got); err != nil || !reflect.DeepEqual(s, got) {
		t.Fatal("state roundtrip", err)
	}
	for _, bad := range []string{`{"revision":1}`, "{} {}", "null", strings.Repeat(" ", MaxMessageSize) + "{}"} {
		if NewMessageReader(strings.NewReader(bad+"\n")).Read(&got) == nil {
			t.Error("accepted malformed state")
		}
	}
}

func TestHeader(t *testing.T) {
	for _, addr := range []string{"127.0.0.1:257", "[2001:db8::1]:65432"} {
		a := netip.MustParseAddrPort(addr)
		var b bytes.Buffer
		if err := WriteAddress(&b, a); err != nil {
			t.Fatal(err)
		}
		b.WriteString("hello")
		if got, err := readAddress(&b); err != nil || got != a || b.String() != "hello" {
			t.Fatal(got, err)
		}
	}
	for _, bad := range []string{"", "x", "\x04abc", "\x06abc"} {
		if _, err := readAddress(strings.NewReader(bad)); err == nil {
			t.Error(bad)
		}
	}
}
