package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// Produced by the server (forwarding.rule_line, tunnels.agent_spec, rules_version).
const serverVector = `{"generation": 4, "hash": "114b023a85e5", "rules": [{"id": 3, "kind": "kernel", "port": 10001, "host": "192.0.2.9", "tport": 80, "route": "", "spec": ""}, {"id": 5, "kind": "tunnel", "port": 0, "host": "192.0.2.10", "tport": 10002, "route": "", "spec": "{\"outbound\":{\"protocol\":\"shadowsocks\",\"settings\":{\"method\":\"aes-128-gcm\",\"password\":\"pw\"}},\"user\":\"f50d6d78-de81-44b4-90c2-66b1b1e92024\"}"}], "tunnel": "{\"egress\":{\"device\":\"eth0\",\"gateway\":\"192.0.2.1\",\"local\":\"192.0.2.200\"},\"listen\":\"\",\"path\":\"/abc\",\"port\":10050,\"protocol\":\"vmess\",\"tls\":{\"self\":\"cdn.example.com\"},\"transport\":\"ws\",\"xray\":{\"assets\":{\"amd64\":{\"name\":\"Xray-linux-64.zip\",\"sha256\":\"b651f7e1d9966ee2c1b1ee1bf8b52c72771824d3065dce96bbc8bcc19ed95f82\",\"size\":16754078},\"arm64\":{\"name\":\"Xray-linux-arm64-v8a.zip\",\"sha256\":\"64ed6858982a7f5eb85d88b811089063bd4f17561f4c8f44e0f1dc8e6f6430be\",\"size\":15231921}},\"version\":\"26.11.9\"}}"}`

func vectorConfig(t *testing.T) Config {
	t.Helper()
	var c Config
	if err := json.Unmarshal([]byte(serverVector), &c); err != nil {
		t.Fatal(err)
	}
	for i := range c.Rules {
		if c.Rules[i].Protocol == "" {
			c.Rules[i].Protocol = "both"
		}
	}
	splitUsers(&c)
	return c
}

func TestServerTunnelSnapshotValidates(t *testing.T) {
	c := vectorConfig(t)
	if len(c.Rules) != 1 || len(c.Users) != 1 || c.Rules[0].Kind != "" || c.Users[0].ID != 5 {
		t.Fatalf("split: %+v / %+v", c.Rules, c.Users)
	}
	if err := validateConfig(c); err != nil {
		t.Fatal(err)
	}
	changed := c
	changed.Users = []Rule{c.Users[0]}
	changed.Users[0].Spec = strings.Replace(c.Users[0].Spec, `"pw"`, `"px"`, 1)
	if err := validateConfig(changed); err == nil {
		t.Fatal("a changed user spec passed the hash")
	}
	changed = c
	changed.Tunnel = strings.Replace(c.Tunnel, "10050", "10051", 1)
	if err := validateConfig(changed); err == nil {
		t.Fatal("a changed tunnel passed the hash")
	}
	changed = c
	changed.Tunnel = ""
	if err := validateConfig(changed); err == nil {
		t.Fatal("tunnel users without a tunnel passed")
	}
	s, err := parseTunnel(c.Tunnel)
	if err != nil {
		t.Fatal(err)
	}
	if p := s.egress(); p != (routeProfile{"192.0.2.200", "eth0", "192.0.2.1"}) {
		t.Fatal(p)
	}
	if _, ok := profiles(c)[s.egress().key()]; !ok {
		t.Fatal("the tunnel egress profile is not installed")
	}
}

func TestParseTunnelRejectsBadSpecs(t *testing.T) {
	c := vectorConfig(t)
	for _, bad := range []string{
		strings.Replace(c.Tunnel, `"vmess"`, `"socks"`, 1),
		strings.Replace(c.Tunnel, `"/abc"`, `"abc"`, 1),
		strings.Replace(c.Tunnel, `"listen":""`, `"listen":"::"`, 1),
		strings.Replace(c.Tunnel, `"26.11.9"`, `"latest"`, 1),
		strings.Replace(c.Tunnel, `"device":"eth0"`, `"device":"eth0;x"`, 1),
		strings.Replace(c.Tunnel, `"port":10050`, `"port":10050,"extra":1`, 1),
	} {
		if _, err := parseTunnel(bad); err == nil {
			t.Fatal("accepted", bad)
		}
	}
}

func TestRenderXray(t *testing.T) {
	c := vectorConfig(t)
	c.Users[0].IP = "192.0.2.10"
	s, _ := parseTunnel(c.Tunnel)
	data, err := renderXray(s, c.Users, "/run/ictl.sock", "-----BEGIN CERTIFICATE-----\nA\n-----END CERTIFICATE-----\n", "K")
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		API      M `json:"api"`
		Inbounds []struct {
			Listen   string `json:"listen"`
			Port     int    `json:"port"`
			Protocol string `json:"protocol"`
			Settings struct {
				Clients []M `json:"clients"`
			} `json:"settings"`
			Stream M `json:"streamSettings"`
		} `json:"inbounds"`
		Outbounds []M `json:"outbounds"`
		Routing   struct {
			Rules []M `json:"rules"`
		} `json:"routing"`
	}
	if err = json.Unmarshal(data, &doc); err != nil {
		t.Fatal(err)
	}
	in := doc.Inbounds[0]
	if in.Listen != "::" || in.Port != 10050 || in.Protocol != "vmess" || len(in.Settings.Clients) != 1 ||
		in.Settings.Clients[0]["id"] != "f50d6d78-de81-44b4-90c2-66b1b1e92024" || in.Settings.Clients[0]["email"] != "r5" {
		t.Fatalf("inbound %+v", in)
	}
	if in.Stream["network"] != "ws" || in.Stream["security"] != "tls" || doc.API["listen"] != "/run/ictl.sock,0600" {
		t.Fatalf("stream %+v api %+v", in.Stream, doc.API)
	}
	if doc.Outbounds[0]["protocol"] != "blackhole" || len(doc.Outbounds) != 2 {
		t.Fatal("users without a rule must reach the blackhole first", doc.Outbounds)
	}
	out := doc.Outbounds[1]
	server := out["settings"].(map[string]any)["servers"].([]any)[0].(map[string]any)
	if out["tag"] != "o5" || out["sendThrough"] != "192.0.2.200" || server["address"] != "192.0.2.10" ||
		server["port"].(float64) != 10002 || server["password"] != "pw" {
		t.Fatalf("outbound %+v", out)
	}
	mark := out["streamSettings"].(map[string]any)["sockopt"].(map[string]any)["mark"].(float64)
	if int(mark) != s.egress().mark() {
		t.Fatal("the outbound does not use the egress profile's mark", mark)
	}
	if r := doc.Routing.Rules[0]; r["outboundTag"] != "o5" || r["ruleTag"] != "u5" {
		t.Fatal(r)
	}
}

// xhttpTunnel is the vector's tunnel as VLESS over XHTTP, with settings as the server sends them.
func xhttpTunnel(c Config, xhttp string) string {
	t := strings.Replace(c.Tunnel, `"vmess"`, `"vless"`, 1)
	return strings.Replace(t, `"transport":"ws"`, `"transport":"xhttp","xhttp":`+xhttp, 1)
}

func TestXHTTPTunnel(t *testing.T) {
	c := vectorConfig(t)
	s, err := parseTunnel(xhttpTunnel(c, `{"scMaxBufferedPosts":50,"xPaddingBytes":"200-800"}`))
	if err != nil {
		t.Fatal(err)
	}
	data, err := renderXray(s, c.Users, "/run/ictl.sock", "C", "K")
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Inbounds []struct {
			Stream struct {
				Network string `json:"network"`
				XHTTP   M      `json:"xhttpSettings"`
			} `json:"streamSettings"`
		} `json:"inbounds"`
	}
	if err = json.Unmarshal(data, &doc); err != nil {
		t.Fatal(err)
	}
	in := doc.Inbounds[0].Stream
	if in.Network != "xhttp" || in.XHTTP["path"] != "/abc" || in.XHTTP["scMaxBufferedPosts"].(float64) != 50 ||
		in.XHTTP["xPaddingBytes"] != "200-800" || len(in.XHTTP) != 3 {
		t.Fatalf("stream %+v", in)
	}
	for _, bad := range []string{
		strings.Replace(xhttpTunnel(c, `{}`), `"vless"`, `"vmess"`, 1),
		strings.Replace(xhttpTunnel(c, `{}`), `,"xhttp":{}`, ``, 1),
		strings.Replace(c.Tunnel, `"transport":"ws"`, `"transport":"ws","xhttp":{}`, 1),
		xhttpTunnel(c, `{"host":"a.example.com"}`),
		xhttpTunnel(c, `{"downloadSettings":{}}`),
	} {
		if _, err := parseTunnel(bad); err == nil {
			t.Fatal("accepted", bad)
		}
	}
}

func TestXrayStatsDuringUpgrade(t *testing.T) {
	a := &Agent{root: t.TempDir()}
	if err := os.MkdirAll(a.path("xray"), 0700); err != nil {
		t.Fatal(err)
	}
	write := func(name, content string) {
		t.Helper()
		if err := os.WriteFile(a.path("xray/"+name), []byte(content), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("binary", "/old/xray")
	write("api-port", "30555\n")
	oldRun, oldCtl := xrayRun, systemctl
	t.Cleanup(func() { xrayRun, systemctl = oldRun, oldCtl })
	systemctl = func(...string) ([]byte, error) { return []byte(strings.Repeat("a", 32)), nil }
	for _, listen := range []string{"127.0.0.1:30555", "127.0.0.1:30556", a.apiSocket() + ",0600"} {
		write("config.json", "{\"api\":{\"listen\":\""+listen+"\"}}")
		want := a.apiServer()
		if listen == "127.0.0.1:30555" {
			want = "--server=" + listen
		}
		xrayRun = func(_ context.Context, _ string, _ []byte, args ...string) ([]byte, error) {
			if args[1] != "statsquery" || args[2] != want {
				t.Fatal(args, want)
			}
			return []byte("{}"), nil
		}
		if _, _, state := a.xrayStatsFor(context.Background()); state != "read" {
			t.Fatal(state)
		}
	}
}

func TestParseStats(t *testing.T) {
	values, ok := parseStats([]byte(`{"stat":[{"name":"user>>>r12>>>traffic>>>uplink","value":312},
		{"name":"user>>>r12>>>traffic>>>downlink"},{"name":"user>>>r3>>>traffic>>>downlink","value":9},
		{"name":"inbound>>>entry>>>traffic>>>uplink","value":1}]}`))
	if !ok || values[12] != [2]uint64{312, 0} || values[3] != [2]uint64{0, 9} || len(values) != 2 {
		t.Fatal(values, ok)
	}
	if values, ok = parseStats([]byte("{}\n")); !ok || len(values) != 0 {
		t.Fatal("an empty query is a valid read")
	}
}

type xrayFake struct {
	calls  [][]string
	active bool
}

func (f *xrayFake) install(t *testing.T) {
	oldRun, oldCtl := xrayRun, systemctl
	t.Cleanup(func() { xrayRun, systemctl = oldRun, oldCtl })
	xrayRun = func(_ context.Context, _ string, _ []byte, args ...string) ([]byte, error) {
		f.calls = append(f.calls, args)
		switch {
		case len(args) > 1 && args[1] == "adu":
			return []byte("Added 1 user(s) in total.\n"), nil
		case len(args) > 1 && args[1] == "rmu":
			return []byte("Removed 1 user(s) in total.\n"), nil
		}
		return nil, nil
	}
	systemctl = func(args ...string) ([]byte, error) {
		f.calls = append(f.calls, append([]string{"systemctl"}, args...))
		switch args[0] {
		case "is-active":
			if f.active {
				return []byte("active\n"), nil
			}
			return []byte("inactive\n"), nil
		case "restart":
			f.active = true
		case "disable":
			f.active = false
		}
		return nil, nil
	}
}

func (f *xrayFake) commands() []string {
	out := []string{}
	for _, c := range f.calls {
		if c[0] == "api" {
			out = append(out, c[1])
		} else if c[0] == "systemctl" && c[1] != "is-active" {
			out = append(out, strings.Join(c, " "))
		}
	}
	f.calls = nil
	return out
}

func TestApplyTunnelRestartsOnceThenUpdatesUsersInPlace(t *testing.T) {
	fake := &xrayFake{}
	fake.install(t)
	c := vectorConfig(t)
	c.Tunnel = strings.Replace(c.Tunnel, `"egress":{"device":"eth0","gateway":"192.0.2.1","local":"192.0.2.200"}`, `"egress":null`, 1)
	c.Users[0].IP = "192.0.2.10"
	a := &Agent{root: t.TempDir(), config: c}
	s, _ := parseTunnel(c.Tunnel)
	if err := os.MkdirAll(filepath.Dir(a.xrayBinary(s)), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(a.xrayBinary(s), []byte("#!/bin/false\n"), 0755); err != nil {
		t.Fatal(err)
	}
	if err := a.applyTunnel(context.Background()); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(fake.commands(), ","); got != "systemctl restart ictl-xray" {
		t.Fatal("first start:", got)
	}
	if a.tunnel.State != "running" || a.tunnel.CertDomain != "cdn.example.com" || a.tunnel.Spec != specDigest(c.Tunnel) {
		t.Fatalf("%+v", a.tunnel)
	}
	// A second user: no restart, only the API.
	second := c.Users[0]
	second.ID, second.IP = 9, "192.0.2.11"
	a.config.Users = append(append([]Rule{}, c.Users...), second)
	if err := a.applyTunnel(context.Background()); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(fake.commands(), ","); got != "ado,adrules,adu" {
		t.Fatal("hot add:", got)
	}
	// Removing the first user, unchanged otherwise.
	a.config.Users = []Rule{second}
	if err := a.applyTunnel(context.Background()); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(fake.commands(), ","); got != "rmu,rmrules,rmo" {
		t.Fatal("hot remove:", got)
	}
	// A new egress changes every user's outbound: they are replaced in place.
	a.config.Tunnel = vectorConfig(t).Tunnel
	if err := a.applyTunnel(context.Background()); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(fake.commands(), ","); got != "rmu,rmrules,rmo,ado,adrules,adu" {
		t.Fatal("new egress:", got)
	}
	// A new listen port changes the inbound itself: restart.
	a.config.Tunnel = strings.Replace(a.config.Tunnel, "10050", "10060", 1)
	if err := a.applyTunnel(context.Background()); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(fake.commands(), ","); got != "systemctl restart ictl-xray" {
		t.Fatal("new port:", got)
	}
	// Disabling removes Xray's state.
	a.config.Tunnel, a.config.Users = "", nil
	if err := a.applyTunnel(context.Background()); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(a.path("xray")); !os.IsNotExist(err) || a.tunnel.State != "" {
		t.Fatal("xray state kept after disabling", err, a.tunnel)
	}
}

func TestBrokenTunnelFailsTheApplyOnlyWithUsers(t *testing.T) {
	fake := &xrayFake{}
	fake.install(t)
	c := vectorConfig(t)
	c.Tunnel = strings.Replace(c.Tunnel, `{"self":"cdn.example.com"}`, `{"cert":"x","key":"y"}`, 1)
	a := &Agent{root: t.TempDir(), config: c}
	s, _ := parseTunnel(c.Tunnel)
	_ = os.MkdirAll(filepath.Dir(a.xrayBinary(s)), 0700)
	_ = os.WriteFile(a.xrayBinary(s), nil, 0755)
	if err := a.applyTunnel(context.Background()); err == nil || !strings.Contains(err.Error(), "证书") {
		t.Fatal("a bad certificate with users must fail the apply:", err)
	}
	a.config.Users = nil
	if err := a.applyTunnel(context.Background()); err != nil || a.tunnel.State != "error" {
		t.Fatal("without users it is the tunnel's status only:", err, a.tunnel)
	}
}

func installXray(t *testing.T, a *Agent, tunnel string) {
	t.Helper()
	s, err := parseTunnel(tunnel)
	if err != nil {
		t.Fatal(err)
	}
	if err = os.MkdirAll(filepath.Dir(a.xrayBinary(s)), 0700); err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(a.xrayBinary(s), nil, 0755); err != nil {
		t.Fatal(err)
	}
}

func TestTunnelStopsXrayRatherThanKeepARemovedUser(t *testing.T) {
	fake := &xrayFake{}
	fake.install(t)
	c := vectorConfig(t)
	c.Users[0].IP = "192.0.2.10"
	second := c.Users[0]
	second.ID = 9
	c.Users = append(c.Users, second)
	a := &Agent{root: t.TempDir(), config: c}
	installXray(t, a, c.Tunnel)
	if err := a.applyTunnel(context.Background()); err != nil {
		t.Fatal(err)
	}
	fake.commands()
	// A new Xray version downloads while the old one keeps serving the same users.
	bumped := strings.Replace(c.Tunnel, `"version":"26.11.9"`, `"version":"26.11.10"`, 1)
	a.config.Tunnel = bumped
	if err := a.applyTunnel(context.Background()); err != nil || a.tunnel.State != "installing" {
		t.Fatal(err, a.tunnel)
	}
	if got := fake.commands(); len(got) != 0 || !fake.active {
		t.Fatal("download with the same users:", got)
	}
	// A user removed meanwhile must not keep passing through the old Xray.
	a.config.Users = c.Users[:1]
	if err := a.applyTunnel(context.Background()); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(fake.commands(), ","); got != "systemctl disable --now ictl-xray" {
		t.Fatal("removed user during download:", got)
	}
	// Installed: Xray starts with the new configuration and the old version goes.
	installXray(t, a, bumped)
	if err := a.applyTunnel(context.Background()); err != nil || a.tunnel.State != "running" {
		t.Fatal(err, a.tunnel)
	}
	if got := strings.Join(fake.commands(), ","); got != "systemctl restart ictl-xray" {
		t.Fatal("after install:", got)
	}
	if _, err := os.Stat(a.path("xray/26.11.9")); !os.IsNotExist(err) {
		t.Fatal("the old version was kept", err)
	}
	if _, err := os.Stat(a.path("xray/pending")); !os.IsNotExist(err) {
		t.Fatal("pending kept after a successful apply", err)
	}
	// The last user removed together with a broken spec: nobody passes.
	a.config.Users = nil
	a.config.Tunnel = strings.Replace(bumped, `"listen":""`, `"listen":"192.0.2.254"`, 1)
	if err := a.applyTunnel(context.Background()); err != nil || a.tunnel.State != "error" {
		t.Fatal(err, a.tunnel)
	}
	if got := strings.Join(fake.commands(), ","); got != "systemctl disable --now ictl-xray" {
		t.Fatal("broken spec without users:", got)
	}
}

func TestParseConfigReadsTunnelLines(t *testing.T) {
	c := vectorConfig(t)
	c.Tunnel = strings.Replace(c.Tunnel, `{"self":"cdn.example.com"}`,
		`{"cert":"-----BEGIN CERTIFICATE-----\nA\n-----END CERTIFICATE-----\n","key":"-----BEGIN PRIVATE KEY-----\nB\n-----END PRIVATE KEY-----\n"}`, 1)
	c.Users[0].Spec = strings.Replace(c.Users[0].Spec, `"pw"`, `"p w"`, 1)
	lines := []string{
		"3 both 10001 192.0.2.9 80",
		fmt.Sprintf("5 tunnel 0 192.0.2.10 10002 %s", c.Users[0].Spec),
		"tunnel " + c.Tunnel,
	}
	sum := sha256.Sum256([]byte(strings.Join(lines, "\n")))
	text := "v=" + hex.EncodeToString(sum[:])[:12] + "\n" + strings.Join(lines, "\n") + "\n"
	got, err := parseConfig([]byte(text), 4)
	if err != nil {
		t.Fatal(err)
	}
	splitUsers(&got)
	if got.Tunnel != c.Tunnel || len(got.Rules) != 1 || len(got.Users) != 1 || got.Users[0].Spec != c.Users[0].Spec ||
		got.Users[0].Kind != "tunnel" || got.Users[0].TargetPort != 10002 {
		t.Fatalf("%+v", got)
	}
}

func TestXrayUsageOutlivesTheKernelTable(t *testing.T) {
	a := &Agent{root: t.TempDir(), usage: map[string]*Usage{
		"5/tcp/a": {RuleID: 5, Protocol: "tcp", Epoch: "a", KernelEpoch: "x0123", Active: true, Down: "5000"},
		"3/tcp/b": {RuleID: 3, Protocol: "tcp", Epoch: "b", KernelEpoch: "0123", Active: true, Down: "10"},
	}}
	if err := a.sampleState(nil, false, time.Now()); err != nil {
		t.Fatal(err)
	}
	if !a.usage["5/tcp/a"].Active || a.usage["3/tcp/b"].Active {
		t.Fatal("only kernel counters are lost with the table", a.usage["5/tcp/a"], a.usage["3/tcp/b"])
	}
}

func TestTunnelRestartRollbackAndStopFailure(t *testing.T) {
	fake := &xrayFake{}
	fake.install(t)
	c := vectorConfig(t)
	c.Users[0].IP = "192.0.2.10"
	a := &Agent{root: t.TempDir(), config: c}
	installXray(t, a, c.Tunnel)
	if err := a.applyTunnel(context.Background()); err != nil {
		t.Fatal(err)
	}
	old := readText(a.path("xray/config.json"))
	ctl := systemctl
	failNext := "restart"
	systemctl = func(args ...string) ([]byte, error) {
		if args[0] == failNext {
			failNext = ""
			return nil, fmt.Errorf("test failure")
		}
		return ctl(args...)
	}
	a.config.Tunnel = strings.Replace(c.Tunnel, "10050", "10060", 1)
	err := a.applyTunnel(context.Background())
	if err == nil || !strings.Contains(err.Error(), "已恢复原隧道") || !fake.active ||
		a.tunnel.State != "error" || readText(a.path("xray/config.json")) != old {
		t.Fatalf("missing rollback: %v %+v", err, a.tunnel)
	}
	if _, err := os.Stat(a.path("xray/pending")); !os.IsNotExist(err) {
		t.Fatal("rollback left an unfinished apply", err)
	}
	failNext = "disable"
	if err := a.removeTunnel(); err == nil || !fake.active || readText(a.path("xray/config.json")) != old {
		t.Fatal("failed stop must preserve state", err)
	}
	// A failed restart with a revoked user must never restore the old credential.
	a.config.Users = nil
	failNext = "restart"
	if err := a.applyTunnel(context.Background()); err != nil || fake.active || a.tunnel.State != "error" {
		t.Fatal("restored a revoked user", err, a.tunnel)
	}
}

func TestTunnelOnlyPortConflicts(t *testing.T) {
	a := fakeAppliedAgent(t)
	c := Config{Tunnel: vectorConfig(t).Tunnel}
	if !strings.Contains(string(a.projection(c)), "0 tcp 10050 ") {
		t.Fatal("missing ipt.sh reservation")
	}
	for _, proto := range []string{"udp", "tcp", "both"} {
		if err := os.WriteFile(a.path("peer.conf"), []byte("10050 host 443 "+proto+" name\n"), 0600); err != nil {
			t.Fatal(err)
		}
		_, _, err := a.prepareNFT(c)
		if (err == nil) != (proto == "udp") || err != nil && !strings.Contains(err.Error(), "ipt.sh") {
			t.Fatalf("saved %s: %v", proto, err)
		}
	}
	if err := os.Remove(a.path("peer.conf")); err != nil {
		t.Fatal(err)
	}
	doc := M{"nftables": []any{
		obj("chain", M{"family": "ip", "table": "foreign", "name": "pre", "type": "nat", "hook": "prerouting"}),
		obj("rule", M{"family": "ip", "table": "foreign", "chain": "pre", "expr": []any{match(payload("tcp", "dport"), 10050), obj("dnat", M{"addr": "192.0.2.9"})}}),
	}}
	if err := a.checkConflictsWith(c, doc); err == nil || !strings.Contains(err.Error(), "nft") {
		t.Fatal("missed foreign DNAT", err)
	}
	ctl := systemctl
	t.Cleanup(func() { systemctl = ctl })
	systemctl = func(args ...string) ([]byte, error) { return []byte("293\n"), nil }
	for _, pid := range []string{"293", "1293"} {
		script := "#!/bin/sh\necho 'LISTEN 0 128 *:10050 *:* users:((xray,pid=" + pid + ",fd=5))'\n"
		if err := os.WriteFile(a.path("ss"), []byte(script), 0700); err != nil {
			t.Fatal(err)
		}
		if err := a.checkConflictsWith(c, M{}); (err == nil) != (pid == "293") {
			t.Fatal("listener ownership", pid, err)
		}
	}
}
