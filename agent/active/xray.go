package main

// The Xray tunnel: one inbound a CDN pulls from, one user per configuration whose
// entry uses it, each routed to its own outbound towards the next hop. Xray runs as
// its own systemd service, so agent restarts and updates keep tunnel connections.

import (
	"archive/zip"
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"maps"
	"math/big"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"
)

const xrayService = "ictl-xray"

// Side effects outside the state directory, replaceable in tests.
var (
	xrayUnitPath = "/etc/systemd/system/" + xrayService + ".service"
	systemctl    = func(args ...string) ([]byte, error) { return run(nil, "systemctl", args...) }
	xrayRun      = func(ctx context.Context, bin string, input []byte, args ...string) ([]byte, error) {
		return command(ctx, input, bin, args...)
	}
)

type xrayAsset struct {
	Name   string `json:"name"`
	Size   int64  `json:"size"`
	SHA256 string `json:"sha256"`
}

type tunnelSpec struct {
	Xray struct {
		Version string               `json:"version"`
		Assets  map[string]xrayAsset `json:"assets"`
	} `json:"xray"`
	Protocol  string `json:"protocol"`
	Transport string `json:"transport"`
	Listen    string `json:"listen"`
	Port      int    `json:"port"`
	Path      string `json:"path"`
	// XHTTP holds xhttpSettings beyond the path, by Xray's names; the server checks the values.
	XHTTP map[string]any `json:"xhttp"`
	TLS   *struct {
		Self string `json:"self"`
		Cert string `json:"cert"`
		Key  string `json:"key"`
	} `json:"tls"`
	Egress *struct {
		Local   string `json:"local"`
		Device  string `json:"device"`
		Gateway string `json:"gateway"`
	} `json:"egress"`
}

type tunnelUser struct {
	User     string `json:"user"`
	Outbound struct {
		Protocol       string         `json:"protocol"`
		Settings       map[string]any `json:"settings"`
		StreamSettings map[string]any `json:"streamSettings,omitempty"`
	} `json:"outbound"`
}

// tunnelState is what the panel sees; Spec names the spec it describes.
type tunnelState struct {
	State, Spec, Error, Version, CertDomain, CertExpires string
}

func (s tunnelState) report() M {
	out := M{"state": s.State, "spec": s.Spec, "error": s.Error, "version": s.Version}
	if s.CertDomain != "" {
		out["cert_domain"], out["cert_expires"] = s.CertDomain, s.CertExpires
	}
	return out
}

var (
	versionRE   = regexp.MustCompile(`^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}$`)
	assetRE     = regexp.MustCompile(`^Xray-linux-[A-Za-z0-9-]{1,32}\.zip$`)
	sha256RE    = regexp.MustCompile(`^[0-9a-f]{64}$`)
	wsPathRE    = regexp.MustCompile(`^/[A-Za-z0-9._~/-]{0,127}$`)
	serviceRE   = regexp.MustCompile(`^[A-Za-z0-9._-]{1,64}$`)
	statNameRE  = regexp.MustCompile(`^user>>>r([0-9]{1,19})>>>traffic>>>(uplink|downlink)$`)
	invocationR = regexp.MustCompile(`^[0-9a-f]{32}$`)
)

// xhttpKeys are the xhttpSettings a node may get: none that names a host, path or another stream.
var xhttpKeys = []string{"mode", "xPaddingBytes", "xPaddingObfsMode", "xPaddingKey", "xPaddingHeader",
	"xPaddingPlacement", "xPaddingMethod", "uplinkHTTPMethod", "sessionIDPlacement", "sessionIDKey",
	"sessionIDTable", "sessionIDLength", "seqPlacement", "seqKey", "uplinkDataPlacement", "uplinkDataKey",
	"uplinkChunkSize", "scMaxEachPostBytes", "scMaxBufferedPosts", "scStreamUpServerSecs", "noSSEHeader",
	"serverMaxHeaderBytes"}

func specDigest(spec string) string {
	sum := sha256.Sum256([]byte(spec))
	return hex.EncodeToString(sum[:])[:12]
}

func parseTunnel(text string) (*tunnelSpec, error) {
	var s tunnelSpec
	d := json.NewDecoder(strings.NewReader(text))
	d.DisallowUnknownFields()
	if err := d.Decode(&s); err != nil {
		return nil, errors.New("隧道配置无效")
	}
	asset, ok := s.Xray.Assets[runtime.GOARCH]
	switch {
	case !versionRE.MatchString(s.Xray.Version):
		return nil, errors.New("无效的 Xray 版本")
	case !ok || !assetRE.MatchString(asset.Name) || !sha256RE.MatchString(asset.SHA256) || asset.Size < 1 || asset.Size > 128<<20:
		return nil, errors.New("Xray 不支持本机架构 " + runtime.GOARCH)
	case !slices.Contains([]string{"vmess", "vless", "trojan"}, s.Protocol):
		return nil, errors.New("无效的隧道协议")
	case s.Port < 1 || s.Port > 65535:
		return nil, errors.New("无效的隧道端口")
	case s.Transport == "grpc" && !serviceRE.MatchString(s.Path),
		s.Transport != "grpc" && !wsPathRE.MatchString(s.Path),
		!slices.Contains([]string{"ws", "httpupgrade", "grpc", "xhttp"}, s.Transport),
		s.Transport == "xhttp" && s.Protocol != "vless",
		(s.Transport == "xhttp") != (s.XHTTP != nil):
		return nil, errors.New("无效的隧道传输设置")
	}
	for k := range s.XHTTP {
		if !slices.Contains(xhttpKeys, k) {
			return nil, errors.New("无效的 XHTTP 参数 " + k)
		}
	}
	if s.Listen != "" {
		ip := net.ParseIP(s.Listen)
		if ip == nil || ip.String() != s.Listen || ip.IsUnspecified() || ip.IsMulticast() {
			return nil, errors.New("无效的隧道监听地址")
		}
	}
	if s.TLS != nil && (s.TLS.Self == "") == (s.TLS.Cert == "" || s.TLS.Key == "") {
		return nil, errors.New("无效的隧道证书设置")
	}
	if e := s.Egress; e != nil {
		local := net.ParseIP(e.Local)
		if local == nil || local.To4() == nil || local.String() != e.Local || !deviceRE.MatchString(e.Device) ||
			e.Gateway != "" && (net.ParseIP(e.Gateway) == nil || net.ParseIP(e.Gateway).To4() == nil) {
			return nil, errors.New("无效的隧道出口")
		}
	}
	return &s, nil
}

func (s *tunnelSpec) egress() routeProfile {
	if s == nil || s.Egress == nil {
		return routeProfile{}
	}
	gateway := s.Egress.Gateway
	if gateway == "" {
		gateway = "-"
	}
	return routeProfile{s.Egress.Local, s.Egress.Device, gateway}
}

func parseUser(text string) (*tunnelUser, error) {
	var u tunnelUser
	if err := json.Unmarshal([]byte(text), &u); err != nil || u.User == "" || len(u.User) > 64 ||
		!slices.Contains([]string{"shadowsocks", "vless"}, u.Outbound.Protocol) || u.Outbound.Settings == nil {
		return nil, errors.New("无效的隧道用户")
	}
	return &u, nil
}

// splitUsers moves tunnel rules out of the nftables rules; nothing below the
// kernel apply ever sees them.
func splitUsers(c *Config) {
	kernel := c.Rules[:0:0]
	for _, r := range c.Rules {
		if r.Kind == "tunnel" {
			r.Protocol = ""
			c.Users = append(c.Users, r)
		} else {
			r.Kind = "" // Kernel rules stay identical to those of earlier agents.
			kernel = append(kernel, r)
		}
	}
	c.Rules = kernel
}

func pemLines(text string) []string {
	return strings.Split(strings.TrimSpace(text), "\n")
}

// renderXray builds the whole Xray configuration. Users with no rule go to the
// blackhole, so a half-applied user never reaches another user's target.
func renderXray(s *tunnelSpec, users []Rule, apiPath, cert, key string) ([]byte, error) {
	clients := []any{}
	outbounds := []any{M{"tag": "block", "protocol": "blackhole"}}
	rules := []any{}
	ordered := append([]Rule(nil), users...)
	sort.Slice(ordered, func(i, j int) bool { return ordered[i].ID < ordered[j].ID })
	for _, r := range ordered {
		u, err := parseUser(r.Spec)
		if err != nil {
			return nil, err
		}
		clients = append(clients, client(s, r.ID, u.User))
		outbounds = append(outbounds, outbound(s, r, u))
		rules = append(rules, rule(r.ID))
	}
	listen := s.Listen
	if listen == "" {
		listen = "::"
	}
	inbound := M{"tag": "entry", "listen": listen, "port": s.Port, "protocol": s.Protocol,
		"settings": inboundSettings(s, clients), "streamSettings": stream(s, cert, key)}
	return json.MarshalIndent(M{
		"log":       M{"loglevel": "warning"},
		"api":       M{"tag": "api", "listen": apiPath + ",0600", "services": []string{"HandlerService", "StatsService", "RoutingService"}},
		"stats":     M{},
		"policy":    M{"levels": M{"0": M{"statsUserUplink": true, "statsUserDownlink": true}}},
		"inbounds":  []any{inbound},
		"outbounds": outbounds,
		"routing":   M{"rules": rules},
	}, "", " ")
}

func client(s *tunnelSpec, id int64, user string) M {
	c := M{"email": fmt.Sprintf("r%d", id), "level": 0}
	if s.Protocol == "trojan" {
		c["password"] = user
	} else {
		c["id"] = user
	}
	return c
}

func inboundSettings(s *tunnelSpec, clients []any) M {
	settings := M{"clients": clients}
	if s.Protocol == "vless" {
		settings["decryption"] = "none"
	}
	return settings
}

func stream(s *tunnelSpec, cert, key string) M {
	out := M{"network": s.Transport}
	switch s.Transport {
	case "grpc":
		out["grpcSettings"] = M{"serviceName": s.Path}
	case "xhttp":
		settings := M{"path": s.Path}
		for k, v := range s.XHTTP {
			settings[k] = v
		}
		out["xhttpSettings"] = settings
	default:
		out[s.Transport+"Settings"] = M{"path": s.Path}
	}
	if s.TLS != nil {
		out["security"] = "tls"
		out["tlsSettings"] = M{"certificates": []any{M{"certificate": pemLines(cert), "key": pemLines(key)}}}
	}
	return out
}

func outbound(s *tunnelSpec, r Rule, u *tunnelUser) M {
	server := M{}
	for k, v := range u.Outbound.Settings {
		server[k] = v
	}
	var settings M
	if u.Outbound.Protocol == "shadowsocks" {
		server["address"], server["port"] = r.IP, r.TargetPort
		settings = M{"servers": []any{server}}
	} else {
		settings = M{"vnext": []any{M{"address": r.IP, "port": r.TargetPort, "users": []any{server}}}}
	}
	out := M{"tag": fmt.Sprintf("o%d", r.ID), "protocol": u.Outbound.Protocol, "settings": settings}
	streamSettings := M{}
	for k, v := range u.Outbound.StreamSettings {
		streamSettings[k] = v
	}
	if p := s.egress(); p.enabled() {
		// The source address and the policy-routing mark of the kernel's egress profile.
		out["sendThrough"] = p.Local
		streamSettings["sockopt"] = M{"mark": p.mark()}
	}
	if len(streamSettings) > 0 {
		out["streamSettings"] = streamSettings
	}
	return out
}

func rule(id int64) M {
	return M{"ruleTag": fmt.Sprintf("u%d", id), "user": []string{fmt.Sprintf("r%d", id)}, "outboundTag": fmt.Sprintf("o%d", id)}
}

// selfSigned keeps one certificate per origin name; CDNs do not verify it.
func (a *Agent) selfSigned(name string) (string, string, error) {
	var saved struct{ Name, Cert, Key string }
	if readJSON(a.path("xray/self.json"), &saved) == nil && saved.Name == name {
		return saved.Cert, saved.Key, nil
	}
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return "", "", err
	}
	serial, err := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 120))
	if err != nil {
		return "", "", err
	}
	template := x509.Certificate{SerialNumber: serial, Subject: pkix.Name{CommonName: name},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().AddDate(10, 0, 0),
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}
	if ip := net.ParseIP(name); ip != nil {
		template.IPAddresses = []net.IP{ip}
	} else {
		template.DNSNames = []string{name}
	}
	der, err := x509.CreateCertificate(rand.Reader, &template, &template, &key.PublicKey, key)
	if err != nil {
		return "", "", err
	}
	raw, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return "", "", err
	}
	saved.Name = name
	saved.Cert = string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}))
	saved.Key = string(pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: raw}))
	return saved.Cert, saved.Key, atomicJSON(a.path("xray/self.json"), saved)
}

// certificate returns the PEM pair and the name and expiry shown in the panel.
func (a *Agent) certificate(s *tunnelSpec) (cert, key, name, expires string, err error) {
	if s.TLS == nil {
		return "", "", "", "", nil
	}
	cert, key = s.TLS.Cert, s.TLS.Key
	if s.TLS.Self != "" {
		if cert, key, err = a.selfSigned(s.TLS.Self); err != nil {
			return "", "", "", "", err
		}
	}
	pair, err := tls.X509KeyPair([]byte(cert), []byte(key))
	if err != nil {
		return "", "", "", "", errors.New("证书和私钥不匹配或格式无效")
	}
	leaf, err := x509.ParseCertificate(pair.Certificate[0])
	if err != nil {
		return "", "", "", "", errors.New("证书格式无效")
	}
	name = leaf.Subject.CommonName
	if len(leaf.DNSNames) > 0 {
		name = leaf.DNSNames[0]
	} else if len(leaf.IPAddresses) > 0 {
		name = leaf.IPAddresses[0].String()
	}
	return cert, key, name, leaf.NotAfter.UTC().Format(time.RFC3339), nil
}

func (a *Agent) xrayBinary(s *tunnelSpec) string {
	return a.path("xray/" + s.Xray.Version + "/xray")
}

// downloadXray fetches the pinned release zip from the server, resuming a
// partial download, and installs the binary only after the checksum matches.
func (a *Agent) downloadXray(ctx context.Context, s *tunnelSpec) error {
	asset := s.Xray.Assets[runtime.GOARCH]
	part := a.path("xray/download/" + asset.Name + ".part")
	if err := os.MkdirAll(filepath.Dir(part), 0700); err != nil {
		return err
	}
	client, closeClient, err := a.controlClient(ctx)
	if err != nil {
		return err
	}
	defer closeClient()
	for attempt := 0; attempt < 2; attempt++ {
		have := int64(0)
		if info, err := os.Stat(part); err == nil && info.Size() < asset.Size {
			have = info.Size()
		} else if err == nil {
			_ = os.Remove(part)
		}
		req, err := http.NewRequestWithContext(ctx, "GET", a.url+"/v3/artifacts/"+asset.Name, nil)
		if err != nil {
			return err
		}
		req.Header.Set("Authorization", "Bearer "+a.key)
		if have > 0 {
			req.Header.Set("Range", fmt.Sprintf("bytes=%d-", have))
		}
		response, err := client.Do(req)
		if err != nil {
			return err
		}
		flags := os.O_CREATE | os.O_WRONLY | os.O_APPEND
		switch {
		case response.StatusCode == http.StatusPartialContent && have > 0:
		case response.StatusCode == http.StatusOK:
			flags = os.O_CREATE | os.O_WRONLY | os.O_TRUNC
			have = 0
		default:
			response.Body.Close()
			return fmt.Errorf("服务端未提供 Xray：HTTP %d", response.StatusCode)
		}
		f, err := os.OpenFile(part, flags, 0600)
		if err == nil {
			_, err = io.Copy(f, io.LimitReader(response.Body, asset.Size-have))
			if closeErr := f.Close(); err == nil {
				err = closeErr
			}
		}
		response.Body.Close()
		if err != nil {
			return err
		}
		data, err := os.ReadFile(part)
		if err != nil {
			return err
		}
		if int64(len(data)) < asset.Size {
			return errors.New("Xray 下载未完成，稍后继续")
		}
		if sum := sha256.Sum256(data); hex.EncodeToString(sum[:]) != asset.SHA256 {
			_ = os.Remove(part) // A corrupt file cannot be resumed; start over once.
			continue
		}
		binary, err := unzipXray(data)
		if err != nil {
			return err
		}
		if err = atomicBytes(a.xrayBinary(s), binary, 0755); err != nil {
			return err
		}
		return os.Remove(part)
	}
	return errors.New("Xray 校验失败")
}

func unzipXray(data []byte) ([]byte, error) {
	archive, err := zip.NewReader(bytes.NewReader(data), int64(len(data)))
	if err != nil {
		return nil, errors.New("Xray 压缩包无效")
	}
	for _, f := range archive.File {
		if f.Name != "xray" {
			continue
		}
		r, err := f.Open()
		if err != nil {
			return nil, err
		}
		defer r.Close()
		return io.ReadAll(io.LimitReader(r, 256<<20))
	}
	return nil, errors.New("Xray 压缩包缺少 xray")
}

func (a *Agent) unit(bin string) []byte {
	return []byte(`[Unit]
Description=ictl Xray tunnel
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=` + bin + ` run -c ` + a.path("xray/config.json") + `
Restart=on-failure
RestartSec=3
CapabilityBoundingSet=CAP_NET_ADMIN CAP_NET_BIND_SERVICE
AmbientCapabilities=CAP_NET_ADMIN CAP_NET_BIND_SERVICE
NoNewPrivileges=yes
ProtectSystem=strict
RuntimeDirectory=ictl-xray
RuntimeDirectoryMode=0700
UMask=0077
ProtectHome=yes
PrivateTmp=yes
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
`)
}

// The API can change users and routes without authentication. Only the agent
// and its systemd service may access this private Unix socket.
func (a *Agent) apiSocket() string {
	if a.root == "/var/lib/ictl" {
		return "/run/ictl-xray/control.sock"
	}
	return a.path("xray/api/control.sock")
}

func (a *Agent) apiServer() string { return "--server=unix://" + a.apiSocket() }

func xrayActive() bool {
	out, _ := systemctl("is-active", xrayService)
	return strings.TrimSpace(string(out)) == "active"
}

func xrayInvocation() string {
	out, _ := systemctl("show", "-p", "InvocationID", "--value", xrayService)
	id := strings.TrimSpace(string(out))
	if !invocationR.MatchString(id) {
		return ""
	}
	return id
}

func xrayFailure() string {
	out, _ := run(nil, "journalctl", "-u", xrayService, "-n", "20", "-o", "cat", "--no-pager")
	lines := strings.Split(strings.TrimSpace(string(out)), "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		if strings.Contains(lines[i], "Failed to start") || strings.Contains(lines[i], "failed to") {
			return strings.TrimSpace(lines[i])
		}
	}
	return "Xray 未能启动，请查看 journalctl -u " + xrayService
}

// xrayStatsFor reads per-user byte counters: rule ID -> {up, down}, under the
// epoch of the running service. state is "absent" without an installed Xray,
// "failed" when the counters could not be read, and "read" otherwise.
func (a *Agent) xrayStatsFor(ctx context.Context) (map[int64][2]uint64, string, string) {
	bin := readText(a.path("xray/binary"))
	if bin == "" {
		return nil, "", "absent"
	}
	invocation := xrayInvocation()
	if invocation == "" {
		return nil, "", "failed"
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	server := a.apiServer()
	// Collect the last counters before an rc.4 (or older) process restarts.
	// Only read stats from a loopback address matching the installed config.
	if port, err := strconv.Atoi(readText(a.path("xray/api-port"))); err == nil && port > 0 && port <= 65535 {
		var installed struct{ API struct{ Listen string } }
		data, err := os.ReadFile(a.path("xray/config.json"))
		if err == nil && json.Unmarshal(data, &installed) == nil && installed.API.Listen == fmt.Sprintf("127.0.0.1:%d", port) {
			server = "--server=" + installed.API.Listen
		}
	}
	out, err := xrayRun(ctx, bin, nil, "api", "statsquery", server, "-pattern", "user>>>")
	if err != nil {
		return nil, "", "failed"
	}
	values, ok := parseStats(out)
	if !ok {
		return nil, "", "failed"
	}
	return values, "x" + invocation, "read"
}

func parseStats(out []byte) (map[int64][2]uint64, bool) {
	var doc struct {
		Stat []struct {
			Name  string `json:"name"`
			Value uint64 `json:"value"` // A zero counter has no value.
		} `json:"stat"`
	}
	if len(bytes.TrimSpace(out)) == 0 || bytes.Equal(bytes.TrimSpace(out), []byte("{}")) {
		return map[int64][2]uint64{}, true
	}
	if err := json.Unmarshal(out, &doc); err != nil {
		return nil, false
	}
	values := map[int64][2]uint64{}
	for _, s := range doc.Stat {
		m := statNameRE.FindStringSubmatch(s.Name)
		if m == nil {
			continue
		}
		id, _ := strconv.ParseInt(m[1], 10, 64)
		v := values[id]
		if m[2] == "uplink" {
			v[0] = s.Value
		} else {
			v[1] = s.Value
		}
		values[id] = v
	}
	return values, true
}

// xrayAPI runs one handler command and checks its printed result, since some
// commands exit 0 when nothing changed.
func (a *Agent) xrayAPI(ctx context.Context, bin, want string, args []string, doc any) error {
	file := ""
	if doc != nil {
		data, err := json.Marshal(doc)
		if err != nil {
			return err
		}
		file = a.path("xray/api-" + args[0] + ".json")
		if err = atomicBytes(file, data, 0600); err != nil {
			return err
		}
		defer os.Remove(file)
	}
	command := append([]string{"api", args[0], a.apiServer()}, args[1:]...)
	if file != "" {
		command = append(command, file)
	}
	out, err := xrayRun(ctx, bin, nil, command...)
	if err != nil {
		return err
	}
	if want != "" && !strings.Contains(string(out), want) {
		return fmt.Errorf("Xray %s: %s", args[0], strings.TrimSpace(string(out)))
	}
	return nil
}

// renderedUser is one user of a rendered configuration, as canonical JSON.
type renderedUser struct {
	client, outbound, credential string
}

// renderedUsers indexes a rendered configuration's users by rule ID, with its inbound.
func renderedUsers(data []byte) (map[int64]renderedUser, map[string]any, error) {
	var doc struct {
		Inbounds  []map[string]any `json:"inbounds"`
		Outbounds []map[string]any `json:"outbounds"`
	}
	if err := json.Unmarshal(data, &doc); err != nil || len(doc.Inbounds) != 1 {
		return nil, nil, errors.New("Xray 配置无效")
	}
	users := map[int64]renderedUser{}
	inbound := doc.Inbounds[0]
	settings, _ := inbound["settings"].(map[string]any)
	clients, _ := settings["clients"].([]any)
	for _, item := range clients {
		m, _ := item.(map[string]any)
		id, err := strconv.ParseInt(strings.TrimPrefix(fmt.Sprint(m["email"]), "r"), 10, 64)
		if err != nil {
			return nil, nil, errors.New("Xray 配置无效")
		}
		raw, _ := json.Marshal(m)
		u := users[id]
		u.client = string(raw)
		u.credential, _ = m["id"].(string)
		if password, ok := m["password"].(string); ok {
			u.credential = password
		}
		users[id] = u
	}
	for _, m := range doc.Outbounds {
		id, err := strconv.ParseInt(strings.TrimPrefix(fmt.Sprint(m["tag"]), "o"), 10, 64)
		if err != nil {
			continue // The blackhole.
		}
		raw, _ := json.Marshal(m)
		u := users[id]
		u.outbound = string(raw)
		users[id] = u
	}
	return users, inbound, nil
}

// revoked reports whether a rendered configuration admits a user, by ID and
// credential, that the committed users no longer have.
func revoked(previous []byte, users []Rule) bool {
	if len(previous) == 0 {
		return false
	}
	running, _, err := renderedUsers(previous)
	if err != nil {
		return true
	}
	want := map[int64]string{}
	for _, r := range users {
		if u, err := parseUser(r.Spec); err == nil {
			want[r.ID] = u.User
		}
	}
	for id, u := range running {
		if w, ok := want[id]; !ok || w != u.credential {
			return true
		}
	}
	return false
}

// hotUpdate changes only users, outbounds and rules through the API, from the
// running configuration to the next. Removing a user stops its new connections;
// existing ones finish as with the kernel path.
func (a *Agent) hotUpdate(ctx context.Context, bin string, previous, data []byte) error {
	before, _, err := renderedUsers(previous)
	if err != nil {
		return err
	}
	after, inbound, err := renderedUsers(data)
	if err != nil {
		return err
	}
	changed := func(id int64) bool {
		b, okBefore := before[id]
		n, okAfter := after[id]
		return !okBefore || !okAfter || b.client != n.client || b.outbound != n.outbound
	}
	for _, id := range slices.Sorted(maps.Keys(before)) {
		if !changed(id) {
			continue
		}
		email := fmt.Sprintf("r%d", id)
		if err := a.xrayAPI(ctx, bin, "Removed 1", []string{"rmu", "-tag=entry", email}, nil); err != nil {
			return err
		}
		if err := a.xrayAPI(ctx, bin, "", []string{"rmrules", fmt.Sprintf("u%d", id)}, nil); err != nil {
			return err
		}
		if err := a.xrayAPI(ctx, bin, "", []string{"rmo", fmt.Sprintf("o%d", id)}, nil); err != nil {
			return err
		}
	}
	settings, _ := inbound["settings"].(map[string]any)
	for _, id := range slices.Sorted(maps.Keys(after)) {
		if !changed(id) {
			continue
		}
		u := after[id]
		// Outbound and rule first: the user must never reach the blackhole's neighbour.
		if err = a.xrayAPI(ctx, bin, "", []string{"ado"}, M{"outbounds": []any{json.RawMessage(u.outbound)}}); err != nil {
			return err
		}
		if err = a.xrayAPI(ctx, bin, "", []string{"adrules", "-append"}, M{"routing": M{"rules": []any{rule(id)}}}); err != nil {
			return err
		}
		one := M{}
		for k, v := range settings {
			one[k] = v
		}
		one["clients"] = []any{json.RawMessage(u.client)}
		in := M{"tag": "entry", "port": inbound["port"], "protocol": inbound["protocol"], "settings": one}
		if err = a.xrayAPI(ctx, bin, "Added 1", []string{"adu"}, M{"inbounds": []any{in}}); err != nil {
			return err
		}
	}
	return nil
}

// applyTunnel makes Xray run the committed configuration's tunnel. Without users
// a failure is only the tunnel's status; with users it fails the apply. Callers
// hold the rule lock: Xray's counters are sampled before users change.
func (a *Agent) applyTunnel(ctx context.Context) error {
	c := a.config
	if c.Tunnel == "" {
		return a.removeTunnel()
	}
	a.tunnel.Spec = specDigest(c.Tunnel)
	path, pendingPath := a.path("xray/config.json"), a.path("xray/pending")
	previous, _ := os.ReadFile(path)
	// pending: the running Xray may differ from config.json, after an apply
	// that did not finish or a halt.
	_, statErr := os.Stat(pendingPath)
	uncertain := statErr == nil
	// halt stops a running Xray that still admits a user the server removed
	// while the committed configuration cannot run.
	halt := func() error {
		if !uncertain && !revoked(previous, c.Users) {
			return nil
		}
		_ = a.sample()
		_ = atomicBytes(pendingPath, nil, 0600)
		return a.stopXray()
	}
	fail := func(err error) error {
		stopErr := halt()
		err = errors.Join(err, stopErr)
		a.tunnel.State, a.tunnel.Error = "error", err.Error()
		if len(c.Users) == 0 && stopErr == nil {
			return nil
		}
		return fmt.Errorf("隧道转发：%w", err)
	}
	s, err := parseTunnel(c.Tunnel)
	if err != nil {
		a.tunnel.Version = ""
		return fail(err)
	}
	a.tunnel.Version = s.Xray.Version
	bin := a.xrayBinary(s)
	if _, err := os.Stat(bin); err != nil {
		if stopErr := halt(); stopErr != nil {
			a.tunnel.State, a.tunnel.Error = "error", stopErr.Error()
			return stopErr
		}
		a.startXrayInstall(s)
		a.tunnel.State, a.tunnel.Error = "installing", ""
		return nil
	}
	if s.Listen == "" && !ipv6Enabled() {
		listen := *s
		listen.Listen = "0.0.0.0" // "::" cannot bind where IPv6 is disabled.
		s = &listen
	} else if s.Listen != "" && !localAddress(s.Listen) {
		return fail(fmt.Errorf("监听地址 %s 不在本机", s.Listen))
	}
	cert, key, name, expires, err := a.certificate(s)
	if err != nil {
		return fail(err)
	}
	a.tunnel.CertDomain, a.tunnel.CertExpires = name, expires
	data, err := renderXray(s, c.Users, a.apiSocket(), cert, key)
	if err != nil {
		return fail(err)
	}
	systemd := a.root == "/var/lib/ictl"
	unit := a.unit(bin)
	var oldUnit []byte
	if systemd {
		oldUnit, err = os.ReadFile(xrayUnitPath)
		if err != nil && !os.IsNotExist(err) {
			return fail(err)
		}
	}
	unitChanged := systemd && !bytes.Equal(oldUnit, unit)
	active := xrayActive()
	if !uncertain && !unitChanged && active && bytes.Equal(previous, data) {
		a.tunnel.State, a.tunnel.Error = "running", ""
		return nil
	}
	test := a.path("xray/test.json")
	if err = atomicBytes(test, data, 0600); err != nil {
		return fail(err)
	}
	defer os.Remove(test)
	if out, err := xrayRun(ctx, bin, nil, "run", "-test", "-c", test); err != nil {
		return fail(fmt.Errorf("Xray 配置检查失败：%s", lastLine(out, err)))
	}
	// Only the users differ: change them in place and keep every other connection.
	hot := !uncertain && !unitChanged && active && len(previous) > 0 && sameBase(previous, data)
	// Keep the last working files until restart succeeds. Never restore a
	// revoked credential, an unfinished apply, or a unit with no restorable metadata.
	oldBin := readText(a.path("xray/binary"))
	canRestore := active && !uncertain && oldBin != "" && len(previous) > 0 &&
		(!systemd || len(oldUnit) > 0) && !revoked(previous, c.Users)
	// From here the running Xray may differ from config.json until the end.
	if err = atomicBytes(pendingPath, nil, 0600); err != nil {
		return fail(err)
	}
	// Take the last sample with the old binary before replacing its metadata.
	_ = a.sample()
	uncertain = true
	apply := func() error {
		if unitChanged {
			if err := atomicBytes(xrayUnitPath, unit, 0644); err != nil {
				return err
			}
		}
		if systemd && (unitChanged || statErr == nil) {
			if _, err := systemctl("daemon-reload"); err != nil {
				return err
			}
			if _, err := systemctl("enable", xrayService); err != nil {
				return err
			}
		}
		if err := atomicBytes(path, data, 0600); err != nil {
			return err
		}
		if err := atomicBytesChanged(a.path("xray/binary"), []byte(bin+"\n"), 0600); err != nil {
			return err
		}
		if hot && a.hotUpdate(ctx, bin, previous, data) == nil {
			return nil
		}
		return a.restartXray(ctx)
	}
	if err := apply(); err != nil {
		if canRestore {
			if restoreErr := a.restoreXray(previous, oldBin, oldUnit, unitChanged); restoreErr == nil {
				uncertain = false
				return fail(errors.Join(fmt.Errorf("%w，已恢复原隧道", err), removeIfExists(pendingPath)))
			} else {
				err = errors.Join(err, fmt.Errorf("恢复原隧道失败：%w", restoreErr))
			}
		}
		return fail(err)
	}
	if err = removeIfExists(pendingPath); err != nil {
		return fail(err)
	}
	_ = removeIfExists(a.path("xray/api-port"))
	a.pruneXray(s)
	a.tunnel.State, a.tunnel.Error = "running", ""
	return nil
}

func (a *Agent) restartXray(ctx context.Context) error {
	if _, err := systemctl("restart", xrayService); err != nil {
		return err
	}
	if !waitXray(ctx) {
		return errors.New(xrayFailure())
	}
	return nil
}

func (a *Agent) restoreXray(previous []byte, bin string, unit []byte, unitChanged bool) error {
	if err := atomicBytes(a.path("xray/config.json"), previous, 0600); err != nil {
		return err
	}
	if err := atomicBytes(a.path("xray/binary"), []byte(bin+"\n"), 0600); err != nil {
		return err
	}
	if unitChanged {
		if err := atomicBytes(xrayUnitPath, unit, 0644); err != nil {
			return err
		}
		if _, err := systemctl("daemon-reload"); err != nil {
			return err
		}
	}
	// A cancelled apply must not cancel recovery.
	return a.restartXray(context.Background())
}

// pruneXray removes earlier versions' binaries once the current one runs.
func (a *Agent) pruneXray(s *tunnelSpec) {
	entries, _ := os.ReadDir(a.path("xray"))
	for _, e := range entries {
		if e.IsDir() && e.Name() != s.Xray.Version && versionRE.MatchString(e.Name()) {
			_ = os.RemoveAll(a.path("xray/" + e.Name()))
		}
	}
}

func ipv6Enabled() bool {
	_, err := os.Stat("/proc/net/if_inet6")
	return err == nil && readText("/proc/sys/net/ipv6/conf/all/disable_ipv6") != "1"
}

func localAddress(ip string) bool {
	addresses, err := net.InterfaceAddrs()
	if err != nil {
		return false
	}
	for _, address := range addresses {
		if local, _, err := net.ParseCIDR(address.String()); err == nil && local.Equal(net.ParseIP(ip)) {
			return true
		}
	}
	return false
}

// waitXray gives a restarted Xray time to bind its ports or exit.
func waitXray(ctx context.Context) bool {
	for i := 0; i < 6; i++ {
		select {
		case <-ctx.Done():
			return false
		case <-time.After(500 * time.Millisecond):
		}
		if !xrayActive() {
			return false
		}
	}
	return true
}

// sameBase compares everything except users, their outbounds and rules.
func sameBase(a, b []byte) bool {
	strip := func(data []byte) string {
		var doc map[string]any
		if json.Unmarshal(data, &doc) != nil {
			return ""
		}
		inbounds, _ := doc["inbounds"].([]any)
		for _, item := range inbounds {
			if in, ok := item.(map[string]any); ok {
				if settings, ok := in["settings"].(map[string]any); ok {
					delete(settings, "clients")
				}
			}
		}
		delete(doc, "outbounds")
		delete(doc, "routing")
		out, _ := json.Marshal(doc)
		return string(out)
	}
	base := strip(a)
	return base != "" && base == strip(b)
}

func lastLine(out []byte, err error) string {
	lines := strings.Split(strings.TrimSpace(string(out)), "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		if strings.TrimSpace(lines[i]) != "" {
			return strings.TrimSpace(lines[i])
		}
	}
	return err.Error()
}

func (a *Agent) startXrayInstall(s *tunnelSpec) {
	if a.xrayInstalling || a.stateMu == nil {
		return
	}
	a.xrayInstalling = true
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Minute)
		defer cancel()
		err := a.downloadXray(ctx, s)
		a.stateMu.Lock()
		defer a.stateMu.Unlock()
		a.xrayInstalling = false
		if err != nil {
			a.tunnel.State, a.tunnel.Error = "error", "Xray 下载失败："+err.Error()
			return
		}
		// A failure shows in the tunnel's status now and in the next maintenance apply.
		_ = a.lockedContext(ctx, func() error { return a.applyTunnel(ctx) })
	}()
}

func (a *Agent) stopXray() error {
	if a.root == "/var/lib/ictl" {
		if _, err := os.Stat(xrayUnitPath); os.IsNotExist(err) && !xrayActive() {
			return nil // A download that never installed a unit.
		}
	}
	if _, err := systemctl("disable", "--now", xrayService); err != nil {
		return fmt.Errorf("停止 Xray 失败：%w", err)
	}
	if xrayActive() {
		return errors.New("Xray 仍在运行，已保留服务和配置")
	}
	return nil
}

// removeTunnel stops Xray and removes it with its unit and state.
func (a *Agent) removeTunnel() error {
	_, statErr := os.Stat(a.path("xray"))
	installed := statErr == nil
	if a.root == "/var/lib/ictl" {
		if _, err := os.Stat(xrayUnitPath); err == nil {
			installed = true
		}
	}
	if !installed {
		return nil
	}
	// Record the final counters before Xray stops and clears them.
	_ = a.sample()
	if err := a.stopXray(); err != nil {
		a.tunnel.State, a.tunnel.Error = "error", err.Error()
		return err
	}
	if a.root == "/var/lib/ictl" {
		if err := removeIfExists(xrayUnitPath); err != nil {
			return err
		}
		if _, err := systemctl("daemon-reload"); err != nil {
			return err
		}
	}
	a.tunnel = tunnelState{}
	return os.RemoveAll(a.path("xray"))
}
