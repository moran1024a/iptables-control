package main

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// TestRealXrayTunnel drives the pinned Xray through applyTunnel: a client, the
// tunnel entry and a Shadowsocks next hop, all on loopback. It needs the release
// zip in ICTL_XRAY_ZIP. As root in a network namespace it also sets an egress.
func TestRealXrayTunnel(t *testing.T) {
	archive := os.Getenv("ICTL_XRAY_ZIP")
	if archive == "" {
		t.Skip("ICTL_XRAY_ZIP is not set")
	}
	data, err := os.ReadFile(archive)
	if err != nil {
		t.Fatal(err)
	}
	program, err := unzipXray(data)
	if err != nil {
		t.Fatal(err)
	}
	root := os.Geteuid() == 0
	if root {
		if out, err := exec.Command("ip", "link", "set", "lo", "up").CombinedOutput(); err != nil {
			t.Fatal(string(out), err)
		}
	}
	dir := t.TempDir()
	bin := filepath.Join(dir, "xray")
	if err = os.WriteFile(bin, program, 0755); err != nil {
		t.Fatal(err)
	}
	echo := echoServer(t)
	next := freePort(t)
	startXray(t, bin, filepath.Join(dir, "next.json"), M{
		"log":      M{"loglevel": "warning"},
		"inbounds": []any{M{"listen": "127.0.0.1", "port": next, "protocol": "shadowsocks", "settings": M{"method": "aes-128-gcm", "password": "pw", "network": "tcp"}}},
		// Freedom refuses private destinations unless allowed.
		"outbounds": []any{M{"protocol": "freedom", "settings": M{"finalRules": []any{M{"action": "allow", "ip": []string{"127.0.0.0/8"}}}}}},
	}, next)

	a := &Agent{root: filepath.Join(dir, "agent"), usage: map[string]*Usage{}}
	unit := &xrayProcess{config: a.path("xray/config.json")}
	unit.install(t)

	var spec map[string]any
	if err = json.Unmarshal([]byte(vectorConfig(t).Tunnel), &spec); err != nil {
		t.Fatal(err)
	}
	entry := freePort(t)
	spec["listen"], spec["port"], spec["path"], spec["tls"], spec["egress"] = "127.0.0.1", entry, "/t", nil, nil
	if root {
		// The source address and mark need CAP_NET_ADMIN, as under systemd.
		spec["egress"] = M{"local": "127.0.0.1", "device": "lo", "gateway": ""}
	}
	tunnel := func() string {
		text, _ := json.Marshal(spec)
		return string(text)
	}
	user := func(id int64, credential string) Rule {
		text, _ := json.Marshal(M{"user": credential, "outbound": M{"protocol": "shadowsocks", "settings": M{"method": "aes-128-gcm", "password": "pw"}}})
		return Rule{ID: id, Kind: "tunnel", Host: "127.0.0.1", IP: "127.0.0.1", TargetPort: next, Spec: string(text)}
	}
	first, second := "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
	a.config = Config{Tunnel: tunnel(), Users: []Rule{user(5, first)}}
	s, _ := parseTunnel(a.config.Tunnel)
	if err = os.MkdirAll(filepath.Dir(a.xrayBinary(s)), 0700); err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(a.xrayBinary(s), program, 0755); err != nil {
		t.Fatal(err)
	}
	apply := func(step string) {
		t.Helper()
		if err := a.applyTunnel(context.Background()); err != nil || a.tunnel.State != "running" {
			t.Fatalf("%s: %v %+v\n%s", step, err, a.tunnel, unit.output.String())
		}
	}
	apply("first start")
	if info, err := os.Stat(a.apiSocket()); err != nil || info.Mode()&os.ModeSocket == 0 || info.Mode().Perm() != 0600 {
		t.Fatalf("expected private API socket: %v %v", info, err)
	}
	started := unit.invocation
	client5 := startClient(t, bin, dir, "c5", first, entry)
	if err = through(client5, echo); err != nil {
		t.Fatal("user 5:", err)
	}
	held := dialThrough(t, client5, echo)

	// A second user is added in place: the running connection survives.
	a.config.Users = []Rule{user(5, first), user(9, second)}
	apply("add user")
	if unit.invocation != started {
		t.Fatal("adding a user restarted Xray")
	}
	client9 := startClient(t, bin, dir, "c9", second, entry)
	if err = through(client9, echo); err != nil {
		t.Fatal("user 9:", err)
	}
	if err = exchange(held, "still here"); err != nil {
		t.Fatal("the held connection broke during the hot update:", err)
	}
	values, epoch, state := a.xrayStatsFor(context.Background())
	if state != "read" || epoch != "x"+started || values[5][0] == 0 || values[5][1] == 0 || values[9][1] == 0 {
		t.Fatal("stats:", values, epoch, state)
	}

	// Removing user 5 refuses its new connections and keeps user 9.
	a.config.Users = []Rule{user(9, second)}
	apply("remove user")
	if err = through(client5, echo); err == nil {
		t.Fatal("a removed user still passes")
	}
	if err = through(client9, echo); err != nil {
		t.Fatal("user 9 after removing 5:", err)
	}

	// A new credential replaces the old one in place.
	third := "33333333-3333-4333-8333-333333333333"
	a.config.Users = []Rule{user(9, third)}
	apply("new credential")
	if err = through(client9, echo); err == nil {
		t.Fatal("the old credential still passes")
	}
	if err = through(startClient(t, bin, dir, "c9b", third, entry), echo); err != nil {
		t.Fatal("new credential:", err)
	}
	if unit.invocation != started {
		t.Fatal("user changes restarted Xray")
	}

	// A new port restarts Xray.
	moved := freePort(t)
	spec["port"] = moved
	a.config.Tunnel = tunnel()
	apply("new port")
	if unit.invocation == started {
		t.Fatal("a new port did not restart Xray")
	}
	if err = through(startClient(t, bin, dir, "c9c", third, moved), echo); err != nil {
		t.Fatal("after restart:", err)
	}

	a.config.Tunnel, a.config.Users = "", nil
	if err = a.applyTunnel(context.Background()); err != nil {
		t.Fatal(err)
	}
	if unit.running() {
		t.Fatal("Xray still runs after removing the tunnel")
	}
	if _, err = os.Stat(a.path("xray")); !os.IsNotExist(err) {
		t.Fatal("xray state kept", err)
	}
}

// xrayProcess stands in for systemd: the unit is a real Xray process.
type xrayProcess struct {
	config, invocation string
	cmd                *exec.Cmd
	done               chan struct{}
	output             strings.Builder
}

func (p *xrayProcess) install(t *testing.T) {
	old := systemctl
	t.Cleanup(func() { systemctl = old; p.stop() })
	systemctl = func(args ...string) ([]byte, error) {
		switch args[0] {
		case "is-active":
			if p.running() {
				return []byte("active\n"), nil
			}
			return []byte("inactive\n"), nil
		case "show":
			return []byte(p.invocation + "\n"), nil
		case "restart":
			p.stop()
			// systemd recreates the private RuntimeDirectory on every start.
			dir := filepath.Join(filepath.Dir(p.config), "api")
			if err := os.RemoveAll(dir); err != nil {
				return nil, err
			}
			if err := os.MkdirAll(dir, 0700); err != nil {
				return nil, err
			}
			bin := strings.TrimSpace(readText(filepath.Join(filepath.Dir(p.config), "binary")))
			p.cmd = exec.Command(bin, "run", "-c", p.config)
			p.cmd.Stdout, p.cmd.Stderr = &p.output, &p.output
			if err := p.cmd.Start(); err != nil {
				return nil, err
			}
			p.done, p.invocation = make(chan struct{}), randomID()
			go func(cmd *exec.Cmd, done chan struct{}) { _ = cmd.Wait(); close(done) }(p.cmd, p.done)
		case "disable":
			p.stop()
		}
		return nil, nil
	}
}

func (p *xrayProcess) running() bool {
	if p.done == nil {
		return false
	}
	select {
	case <-p.done:
		return false
	default:
		return true
	}
}

func (p *xrayProcess) stop() {
	if p.running() {
		_ = p.cmd.Process.Kill()
		<-p.done
	}
}

func freePort(t *testing.T) int {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	return l.Addr().(*net.TCPAddr).Port
}

func echoServer(t *testing.T) int {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { l.Close() })
	go func() {
		for {
			c, err := l.Accept()
			if err != nil {
				return
			}
			go func() { defer c.Close(); _, _ = io.Copy(c, c) }()
		}
	}()
	return l.Addr().(*net.TCPAddr).Port
}

func startXray(t *testing.T, bin, path string, config M, port int) {
	t.Helper()
	data, _ := json.Marshal(config)
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(bin, "run", "-c", path)
	var output strings.Builder
	cmd.Stdout, cmd.Stderr = &output, &output
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = cmd.Process.Kill(); _ = cmd.Wait() })
	for i := 0; i < 100; i++ {
		if c, err := net.DialTimeout("tcp", fmt.Sprintf("127.0.0.1:%d", port), 100*time.Millisecond); err == nil {
			c.Close()
			return
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatal("Xray did not listen:", output.String())
}

// startClient runs a client: a SOCKS inbound to VMess over WebSocket to the entry.
func startClient(t *testing.T, bin, dir, name, id string, entry int) int {
	t.Helper()
	port := freePort(t)
	startXray(t, bin, filepath.Join(dir, name+".json"), M{
		"log":      M{"loglevel": "warning"},
		"inbounds": []any{M{"listen": "127.0.0.1", "port": port, "protocol": "socks", "settings": M{"auth": "noauth"}}},
		"outbounds": []any{M{"protocol": "vmess",
			"settings":       M{"vnext": []any{M{"address": "127.0.0.1", "port": entry, "users": []any{M{"id": id, "security": "auto"}}}}},
			"streamSettings": M{"network": "ws", "wsSettings": M{"path": "/t"}}}},
	}, port)
	return port
}

// dialThrough opens a SOCKS5 connection to the echo server.
func dialThrough(t *testing.T, socks, echo int) net.Conn {
	t.Helper()
	c, err := socksConnect(socks, echo)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { c.Close() })
	if err = exchange(c, "hello"); err != nil {
		t.Fatal(err)
	}
	return c
}

func socksConnect(socks, echo int) (net.Conn, error) {
	c, err := net.DialTimeout("tcp", fmt.Sprintf("127.0.0.1:%d", socks), 2*time.Second)
	if err != nil {
		return nil, err
	}
	_ = c.SetDeadline(time.Now().Add(5 * time.Second))
	request := []byte{5, 1, 0, 5, 1, 0, 1, 127, 0, 0, 1, 0, 0}
	binary.BigEndian.PutUint16(request[11:], uint16(echo))
	reply := make([]byte, 12)
	if _, err = c.Write(request); err == nil {
		_, err = io.ReadFull(c, reply)
	}
	if err != nil || reply[1] != 0 || reply[3] != 0 {
		c.Close()
		return nil, fmt.Errorf("socks: %v %v", err, reply)
	}
	return c, nil
}

func exchange(c net.Conn, text string) error {
	_ = c.SetDeadline(time.Now().Add(5 * time.Second))
	if _, err := c.Write([]byte(text)); err != nil {
		return err
	}
	got := make([]byte, len(text))
	if _, err := io.ReadFull(c, got); err != nil {
		return err
	}
	if string(got) != text {
		return fmt.Errorf("echo %q", got)
	}
	return nil
}

// through opens a new connection through a client and checks one echo.
func through(socks, echo int) error {
	c, err := socksConnect(socks, echo)
	if err != nil {
		return err
	}
	defer c.Close()
	return exchange(c, "ping")
}
