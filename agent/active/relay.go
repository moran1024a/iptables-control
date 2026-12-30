package main

import (
	"bytes"
	"context"
	"crypto/hmac"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"strconv"
	"sync/atomic"
	"time"

	"github.com/moran1024a/iptables-control/agent/active/relay"
)

// The listener and its authorizations live only for this authenticated WSS session.
type managementRelay struct {
	agent    *Agent
	client   *http.Client
	proxied  bool
	slots    chan struct{}
	listener net.Listener
	current  atomic.Pointer[relayPolicy]
}

type relayConfig struct {
	ID                       int64
	Revision, Listen, Source string
	AutoListen               bool `json:"auto_listen"`
	Port                     int
	Clients                  []struct {
		ID         int64
		IP, Secret string
	}
}

type relayPolicy struct {
	id     int64
	peers  map[string]map[int64][]byte
	client *http.Client
}

func (m *managementRelay) stop() {
	if m.listener != nil {
		m.listener.Close()
		m.listener = nil
	}
	m.replace(nil)
}

func (m *managementRelay) replace(p *relayPolicy) {
	if old := m.current.Swap(p); old != nil && old.client != m.client {
		old.client.CloseIdleConnections()
	}
}

func (m *managementRelay) setup(ctx context.Context, body any) M {
	if body == nil {
		m.stop()
		return nil
	}
	raw, err := json.Marshal(body)
	var cfg relayConfig
	if err != nil || json.Unmarshal(raw, &cfg) != nil {
		m.stop()
		return nil
	}
	result := M{"type": "relay_result", "revision": cfg.Revision}
	if err = m.configure(ctx, cfg); err != nil {
		m.stop()
		result["error"] = err.Error()
	} else {
		result["bound_ip"] = m.listener.Addr().(*net.TCPAddr).IP.String()
	}
	return result
}

// A provider can deliver several public addresses to one private interface.
// Never turn an ambiguous choice or an explicit binding into a wildcard.
func relayListenIP(want string, addresses []net.Addr) (string, error) {
	candidate := ""
	ambiguous := false
	for _, address := range addresses {
		a, ok := address.(*net.IPNet)
		if !ok || a.IP.To4() == nil || !a.IP.IsGlobalUnicast() {
			continue
		}
		ip := a.IP.String()
		if ip == want {
			return want, nil
		}
		if candidate != "" && candidate != ip {
			ambiguous = true
		}
		candidate = ip
	}
	if candidate == "" {
		return "", errors.New("未找到可用于中继的本机 IPv4 地址")
	}
	if ambiguous {
		return "", errors.New("入口 IP 未绑定到本机，存在多个本机地址，请指定中继监听 IP")
	}
	return candidate, nil
}

func (m *managementRelay) configure(ctx context.Context, cfg relayConfig) error {
	invalid := errors.New("管理中继配置无效")
	ip := net.ParseIP(cfg.Listen)
	if cfg.ID <= 0 || ip.To4() == nil || ip.IsUnspecified() || ip.IsMulticast() || cfg.Port < 1 || cfg.Port > 65535 {
		return invalid
	}
	if cfg.AutoListen {
		addresses, err := net.InterfaceAddrs()
		if err != nil {
			return errors.New("无法读取中继节点的本机 IP")
		}
		cfg.Listen, err = relayListenIP(cfg.Listen, addresses)
		if err != nil {
			return err
		}
	}
	p := &relayPolicy{id: cfg.ID, client: m.client, peers: make(map[string]map[int64][]byte)}
	for _, c := range cfg.Clients {
		key, err := hex.DecodeString(c.Secret)
		if err != nil || len(key) != 32 || c.ID <= 0 || net.ParseIP(c.IP).To4() == nil {
			return invalid
		}
		if p.peers[c.IP] == nil {
			p.peers[c.IP] = map[int64][]byte{}
		}
		p.peers[c.IP][c.ID] = key
	}
	// A configured SS2022 tunnel owns its public exit. Never bypass it to force a local source.
	if cfg.Source != "" && !m.proxied {
		local := net.ParseIP(cfg.Source)
		if local.To4() == nil || local.IsUnspecified() || local.IsMulticast() {
			return invalid
		}
		addresses, err := net.InterfaceAddrs()
		found := false
		for _, address := range addresses {
			if a, ok := address.(*net.IPNet); ok && local.Equal(a.IP) {
				found = true
				break
			}
		}
		if err != nil || !found {
			return errors.New("本机未发现中继出口 IP")
		}
		_, authority, _, err := controlEndpoint(m.agent.url)
		if err != nil {
			return err
		}
		tr := m.client.Transport.(*http.Transport).Clone()
		dialer := net.Dialer{Timeout: 10 * time.Second, LocalAddr: &net.TCPAddr{IP: local}}
		tr.DialContext = func(ctx context.Context, _, dst string) (net.Conn, error) {
			if dst != authority {
				return nil, invalid
			}
			return dialer.DialContext(ctx, "tcp4", dst)
		}
		p.client = &http.Client{Transport: tr, CheckRedirect: m.client.CheckRedirect}
	}
	addr := net.JoinHostPort(cfg.Listen, strconv.Itoa(cfg.Port))
	if m.listener != nil && m.listener.Addr().String() == addr {
		m.replace(p)
		return nil
	}
	m.stop()
	a := m.agent.snapshot()
	for _, r := range a.config.Rules {
		if r.Port == cfg.Port && r.Protocol != "udp" {
			return errors.New("中继端口已被转发占用")
		}
	}
	if t, _ := parseTunnel(a.config.Tunnel); t != nil && t.Port == cfg.Port {
		return errors.New("中继端口已被隧道占用")
	}
	var cancel context.CancelFunc
	a.prepareCtx, cancel = context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	if err := a.checkConflicts(Config{Rules: []Rule{{Port: cfg.Port, Protocol: "tcp"}}}); err != nil {
		return err
	}
	ln, err := net.Listen("tcp4", addr)
	if err != nil {
		return fmt.Errorf("无法监听 %s，请检查本机监听 IP 和端口", addr)
	}
	m.replace(p)
	m.listener = ln
	go m.serve(ctx, ln)
	return nil
}

func (m *managementRelay) serve(ctx context.Context, ln net.Listener) {
	for {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		ip := conn.RemoteAddr().(*net.TCPAddr).IP.String()
		p := m.current.Load()
		if p == nil || p.peers[ip] == nil {
			conn.Close()
			continue
		}
		select {
		case m.slots <- struct{}{}:
			go func() {
				defer func() { conn.Close(); <-m.slots }()
				_ = relay.Serve(conn, func(node int64) []byte { return p.peers[ip][node] }, func(node int64, data []byte) ([]byte, error) {
					current := m.current.Load()
					if current == nil || !hmac.Equal(current.peers[ip][node], p.peers[ip][node]) {
						return nil, errors.New("中继授权已更新")
					}
					return m.forward(ctx, current, node, ip, data)
				})
			}()
		default:
			conn.Close()
		}
	}
}

func (m *managementRelay) forward(ctx context.Context, p *relayPolicy, node int64, ip string, data []byte) ([]byte, error) {
	if _, err := base64.StdEncoding.DecodeString(string(data)); err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 115*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, m.agent.url, bytes.NewReader(data))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "text/plain")
	req.Header.Set("Authorization", "Bearer "+m.agent.key)
	req.Header.Set("X-Ictl-Relay", fmt.Sprintf("%d,%d,%s", p.id, node, ip))
	resp, err := p.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, errors.New("服务端拒绝中继请求")
	}
	return io.ReadAll(io.LimitReader(resp.Body, relay.MaxResponse+1))
}
