package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"os"
	"strconv"
	"strings"
	"time"
)

const (
	maxControlJSONBytes   = 2 << 20  // 2 MiB for routes/relay JSON
	maxControlIPListBytes = 16 << 20 // 16 MiB for large CIDR lists
	maxRecentWait         = 30 * time.Second
)

type confRoutesPayload struct {
	Routes      []RouteConfig `json:"routes"`
	ForwardAuth *string       `json:"forward_auth,omitempty"`
}

type confIPListPayload struct {
	CIDRs []string `json:"cidrs,omitempty"`
	Files []string `json:"files,omitempty"`
}

type confRelayPayload struct {
	Relay    string `json:"relay"`
	Pin      string `json:"pin,omitempty"`
	CAPath   string `json:"ca_path,omitempty"`
	Insecure bool   `json:"insecure,omitempty"`
}

type gatewayStatsSnapshot struct {
	ActiveConns  int64              `json:"active_conns"`
	TotalConns   int64              `json:"total_conns"`
	RefusedConns int64              `json:"refused_conns"`
	Dropped      int64              `json:"dropped"`
	ForcedAuth   int64              `json:"forced_auth"`
	BytesIn      int64              `json:"bytes_in"`
	BytesOut     int64              `json:"bytes_out"`
	Routes       int                `json:"routes"`
	ForwardAuth  string             `json:"forward_auth,omitempty"`
	IPLists      ipListCounts       `json:"ip_lists"`
	Relay        relayStatusSummary `json:"relay"`
	StartedAt    string             `json:"started_at"`
	Rules        []ruleStat         `json:"rules"`
}

type ipListCounts struct {
	Allow int `json:"allow"`
	Drop  int `json:"drop"`
	Auth  int `json:"auth"`
}

type relayStatusSummary struct {
	Addr      string `json:"addr,omitempty"`
	Connected bool   `json:"connected"`
}

func listenControlSocket(path string) (net.Listener, error) {
	if info, err := os.Lstat(path); err == nil {
		if info.Mode()&os.ModeSocket == 0 {
			return nil, fmt.Errorf("control path %s exists and is not a unix socket", path)
		}
		if err := os.Remove(path); err != nil {
			return nil, fmt.Errorf("remove stale control socket %s: %w", path, err)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return nil, fmt.Errorf("stat control socket %s: %w", path, err)
	}

	ln, err := net.Listen("unix", path)
	if err != nil {
		return nil, fmt.Errorf("listen control unix %s: %w", path, err)
	}
	if err := os.Chmod(path, 0660); err != nil {
		_ = ln.Close()
		_ = os.Remove(path)
		return nil, fmt.Errorf("chmod control socket %s: %w", path, err)
	}
	return ln, nil
}

func (g *Gateway) controlHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("PUT /v1/conf_routes", g.handlePutConfRoutes)
	mux.HandleFunc("PUT /v1/conf_allowlist", g.handlePutIPList(ActionAllow))
	mux.HandleFunc("PUT /v1/conf_droplist", g.handlePutIPList(ActionDrop))
	mux.HandleFunc("PUT /v1/conf_authlist", g.handlePutIPList(ActionAuth))
	mux.HandleFunc("PUT /v1/conf_relay", g.handlePutConfRelay)
	mux.HandleFunc("GET /v1/stats", g.handleGetStats)
	mux.HandleFunc("PUT /v1/conf_rules", g.handlePutConfRules)
	mux.HandleFunc("GET /v1/recent", g.handleGetRecent)
	mux.HandleFunc("POST /v1/rules_test", g.handleRulesTest)
	if g.dev {
		mux.HandleFunc("POST /v1/dev_inject", g.handleDevInject)
	}
	return mux
}

func writeControlJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func writeControlErr(w http.ResponseWriter, status int, err error) {
	writeControlJSON(w, status, map[string]string{"error": err.Error()})
}

func (g *Gateway) handlePutConfRoutes(w http.ResponseWriter, r *http.Request) {
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxControlJSONBytes))
	if err != nil {
		writeControlErr(w, http.StatusBadRequest, fmt.Errorf("read body: %w", err))
		return
	}
	trimmed := bytes.TrimSpace(body)
	if len(trimmed) == 0 {
		writeControlErr(w, http.StatusBadRequest, errors.New("empty request body"))
		return
	}

	cur := g.routing.Load()
	forwardAuth := cur.forwardAuth
	var routes []RouteConfig

	if trimmed[0] == '[' {
		if err := json.Unmarshal(trimmed, &routes); err != nil {
			writeControlErr(w, http.StatusBadRequest, fmt.Errorf("parse routes JSON: %w", err))
			return
		}
	} else {
		var payload confRoutesPayload
		dec := json.NewDecoder(bytes.NewReader(trimmed))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&payload); err != nil {
			writeControlErr(w, http.StatusBadRequest, fmt.Errorf("parse conf_routes JSON: %w", err))
			return
		}
		routes = payload.Routes
		if payload.ForwardAuth != nil {
			forwardAuth = strings.TrimSpace(*payload.ForwardAuth)
		}
	}

	n, err := g.SetRoutes(routes, forwardAuth)
	if err != nil {
		writeControlErr(w, http.StatusBadRequest, err)
		return
	}
	g.log.Printf("control: reloaded routes (%d routes, forward_auth=%q)", n, forwardAuth)
	writeControlJSON(w, http.StatusOK, map[string]any{"routes": n, "forward_auth": forwardAuth})
}

func (g *Gateway) handlePutIPList(action PolicyAction) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxControlIPListBytes))
		if err != nil {
			writeControlErr(w, http.StatusBadRequest, fmt.Errorf("read body: %w", err))
			return
		}

		ct := strings.ToLower(strings.TrimSpace(strings.Split(r.Header.Get("Content-Type"), ";")[0]))
		trimmed := bytes.TrimSpace(body)

		var set *prefixSet
		if ct == "application/json" || (ct == "" && len(trimmed) > 0 && trimmed[0] == '{') {
			var payload confIPListPayload
			dec := json.NewDecoder(bytes.NewReader(trimmed))
			dec.DisallowUnknownFields()
			if err := dec.Decode(&payload); err != nil {
				writeControlErr(w, http.StatusBadRequest, fmt.Errorf("parse %s JSON: %w", action, err))
				return
			}
			set, err = compilePrefixSetFromLists(payload.CIDRs, payload.Files)
		} else {
			set, err = compilePrefixSetFromReader(bytes.NewReader(body))
		}
		if err != nil {
			writeControlErr(w, http.StatusBadRequest, err)
			return
		}

		g.ipFilter.Replace(action, set)
		g.log.Printf("control: reloaded %slist (%d prefixes)", action, set.len())
		writeControlJSON(w, http.StatusOK, map[string]any{"list": action.String(), "prefixes": set.len()})
	}
}

func (g *Gateway) handlePutConfRelay(w http.ResponseWriter, r *http.Request) {
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxControlJSONBytes))
	if err != nil {
		writeControlErr(w, http.StatusBadRequest, fmt.Errorf("read body: %w", err))
		return
	}
	var payload confRelayPayload
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&payload); err != nil {
		writeControlErr(w, http.StatusBadRequest, fmt.Errorf("parse conf_relay JSON: %w", err))
		return
	}

	if err := g.SetRelay(RelayClientConfig{
		Addr:     strings.TrimSpace(payload.Relay),
		Pin:      strings.TrimSpace(payload.Pin),
		CAPath:   strings.TrimSpace(payload.CAPath),
		Insecure: payload.Insecure,
	}); err != nil {
		writeControlErr(w, http.StatusBadRequest, err)
		return
	}
	g.log.Printf("control: reloaded relay (addr=%q)", strings.TrimSpace(payload.Relay))
	writeControlJSON(w, http.StatusOK, map[string]any{"relay": strings.TrimSpace(payload.Relay)})
}

func (g *Gateway) handleGetStats(w http.ResponseWriter, _ *http.Request) {
	writeControlJSON(w, http.StatusOK, g.StatsSnapshot())
}

type confRulesPayload struct {
	Rules *[]RuleConfig `json:"rules"`
}

type rulesTestPayload struct {
	Rule *RuleConfig `json:"rule"`
}

type devInjectPayload struct {
	Requests []devRequest `json:"requests"`
}

type devRequest struct {
	IP         string            `json:"ip"`
	Host       string            `json:"host"`
	Method     string            `json:"method"`
	Path       string            `json:"path"`
	Query      string            `json:"query"`
	Headers    map[string]string `json:"headers"`
	Status     int               `json:"status"`
	DurationMS float64           `json:"duration_ms"`
}

func decodeControlJSON(w http.ResponseWriter, r *http.Request, name string, v any) bool {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxControlJSONBytes))
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil {
		writeControlErr(w, http.StatusBadRequest, fmt.Errorf("parse %s JSON: %w", name, err))
		return false
	}
	return true
}

func (g *Gateway) handlePutConfRules(w http.ResponseWriter, r *http.Request) {
	var payload confRulesPayload
	if !decodeControlJSON(w, r, "conf_rules", &payload) {
		return
	}
	if payload.Rules == nil {
		writeControlErr(w, http.StatusBadRequest, errors.New(`conf_rules needs a "rules" list ([] clears them)`))
		return
	}
	set, err := compileRules(*payload.Rules, g.rules.Load())
	if err != nil {
		writeControlErr(w, http.StatusBadRequest, err)
		return
	}
	g.rules.Store(set)
	g.log.Printf("control: reloaded rules (%d rules)", len(set.rules))
	writeControlJSON(w, http.StatusOK, map[string]any{"rules": len(set.rules)})
}

func (g *Gateway) handleGetRecent(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	var after uint64
	if s := q.Get("after"); s != "" {
		n, err := strconv.ParseUint(s, 10, 64)
		if err != nil {
			writeControlErr(w, http.StatusBadRequest, fmt.Errorf("after %q is not a sequence number", s))
			return
		}
		after = n
	}
	var wait time.Duration
	if s := q.Get("wait"); s != "" {
		if !q.Has("after") {
			writeControlErr(w, http.StatusBadRequest, errors.New("wait needs after"))
			return
		}
		d, err := time.ParseDuration(s)
		if err != nil || d < 0 || d > maxRecentWait {
			writeControlErr(w, http.StatusBadRequest, fmt.Errorf("wait %q must be a duration from 0s to %s", s, maxRecentWait))
			return
		}
		wait = d
	}

	startedAt := formatJSONTime(g.startedAt)
	reset := false
	if s := q.Get("started"); s != "" && s != startedAt {
		reset = true
		after = 0
		wait = 0
	}

	entries := g.recent.wait(r.Context(), after, wait)
	out := make([]recentJSON, 0, len(entries))
	for i := range entries {
		out = append(out, entries[i].json())
	}
	writeControlJSON(w, http.StatusOK, map[string]any{
		"entries":    out,
		"started_at": startedAt,
		"reset":      reset,
	})
}

func (g *Gateway) handleRulesTest(w http.ResponseWriter, r *http.Request) {
	var payload rulesTestPayload
	if !decodeControlJSON(w, r, "rules_test", &payload) {
		return
	}
	if payload.Rule == nil {
		writeControlErr(w, http.StatusBadRequest, errors.New(`rules_test needs a "rule"`))
		return
	}
	rule, err := compileRule(*payload.Rule)
	if err != nil {
		writeControlErr(w, http.StatusBadRequest, fmt.Errorf("rule %q: %w", payload.Rule.ID, err))
		return
	}
	for _, p := range rule.preds {
		if p.field == fieldHeader && !recordedHeaders[p.header] {
			writeControlErr(w, http.StatusBadRequest, fmt.Errorf("header %s is not recorded, so it cannot be tested", p.header))
			return
		}
	}
	entries := g.recent.since(0)
	seqs := []uint64{}
	ips := map[string]int{}
	for i := len(entries) - 1; i >= 0; i-- {
		v := entries[i].view()
		if matchAll(rule.preds, &v) {
			seqs = append(seqs, entries[i].seq)
			ips[ipString(entries[i].ip)]++
		}
	}
	writeControlJSON(w, http.StatusOK, map[string]any{"tested": len(entries), "matched": len(seqs), "seqs": seqs, "ips": ips})
}

func (g *Gateway) handleDevInject(w http.ResponseWriter, r *http.Request) {
	var payload devInjectPayload
	if !decodeControlJSON(w, r, "dev_inject", &payload) {
		return
	}
	views := make([]reqView, len(payload.Requests))
	for i, dr := range payload.Requests {
		ip, err := netip.ParseAddr(dr.IP)
		if err != nil {
			writeControlErr(w, http.StatusBadRequest, fmt.Errorf("requests[%d]: ip %q is not an IP address", i, dr.IP))
			return
		}
		hdr := http.Header{}
		for k, v := range dr.Headers {
			hdr.Set(k, v)
		}
		views[i] = reqView{ip: ip.Unmap(), host: hostOnly(dr.Host), method: strings.ToUpper(dr.Method), path: dr.Path, query: dr.Query, hdr: hdr}
	}
	for i := range views {
		v := &views[i]
		now := time.Now()
		var decide, shadow *compiledRule
		if !g.ipFilter.Allowlisted(v.ip) {
			decide, shadow = g.rules.Load().evaluate(v, now)
		}
		status := payload.Requests[i].Status
		if decide != nil {
			switch decide.action {
			case ruleDrop:
				status = http.StatusForbidden
			case ruleClose:
				status = 0
			case ruleAuth:
				status = http.StatusUnauthorized
			}
		}
		dur := time.Duration(payload.Requests[i].DurationMS * float64(time.Millisecond))
		g.recent.add(newRecentEntry(v, now, status, dur, decide, shadow))
	}
	writeControlJSON(w, http.StatusOK, map[string]any{"injected": len(views)})
}
