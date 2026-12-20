package main

import (
	"slices"
	"strings"
)

// domainOf is the one of domains that host is or is under, the longest when
// one domain is under another; "" when none.
func domainOf(domains []string, host string) string {
	best := ""
	for _, d := range domains {
		if (host == d || strings.HasSuffix(host, "."+d)) && len(d) > len(best) {
			best = d
		}
	}
	return best
}

// coveringCert is the name of the certificate the frontend keeps for host:
// a domain's own, or the wildcard one label up.
func coveringCert(domains []string, host string) string {
	if slices.Contains(domains, host) {
		return host
	}
	_, parent, _ := strings.Cut(host, ".")
	return "*." + parent
}
