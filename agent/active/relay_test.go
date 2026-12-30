package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/hex"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/moran1024a/iptables-control/agent/active/relay"
)

func TestRelayListenIP(t *testing.T) {
	addrs := func(ips ...string) []net.Addr {
		var out []net.Addr
		for _, ip := range ips {
			out = append(out, &net.IPNet{IP: net.ParseIP(ip)})
		}
		return out
	}
	const public = "192.0.2.8"
	for _, tc := range []struct {
		name  string
		local []net.Addr
		want  string
	}{
		{"exact", addrs("10.0.0.1", "10.1.0.2", public), public},
		{"NAT", addrs("127.0.0.1", "169.254.1.2", "2001:db8::1", "10.0.0.1", "10.0.0.1"), "10.0.0.1"},
		{"different public", addrs("192.0.2.9"), "192.0.2.9"},
		{"ambiguous", addrs("10.0.0.1", "10.1.0.2"), ""},
		{"empty", addrs("127.0.0.1", "::1", "0.0.0.0"), ""},
	} {
		got, err := relayListenIP(public, tc.local)
		if got != tc.want || (err != nil) != (tc.want == "") {
			t.Errorf("%s: got %q, %v", tc.name, got, err)
		}
	}
}

func TestSharedManagementRelay(t *testing.T) {
	dir := t.TempDir()
	for name, out := range map[string]string{"nft": "echo '{\"nftables\":[]}'", "ss": ":", "iptables-save": ":"} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("#!/bin/sh\n"+out+"\n"), 0755); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("PATH", dir+":"+os.Getenv("PATH"))
	var posts atomic.Int32
	body := []byte(base64.StdEncoding.EncodeToString([]byte("sealed request")))
	response := bytes.Repeat([]byte("sealed"), 65000)
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		data, _ := io.ReadAll(r.Body)
		who := r.Header.Get("X-Ictl-Relay")
		if (who != "1,2,127.0.0.1" && who != "1,3,127.0.0.1") || r.Header.Get("Authorization") != "Bearer active" ||
			r.Method != "POST" || r.URL.Path != "/sync" || !bytes.Equal(data, body) || r.ContentLength != int64(len(body)) ||
			!strings.HasPrefix(r.RemoteAddr, "127.0.0.1:") {
			t.Error("invalid envelope or destination")
		}
		posts.Add(1)
		w.Write(response)
	}))
	defer server.Close()
	m := managementRelay{agent: &Agent{root: dir, key: "active", url: server.URL + "/sync", stateMu: &sync.Mutex{}}, client: server.Client(), slots: make(chan struct{}, 4)}
	defer m.stop()
	busy, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer busy.Close()
	addr := busy.Addr().String()
	key := bytes.Repeat([]byte{0x33}, 32)
	member := func(id int64, ip string) M {
		return M{"id": id, "ip": ip, "secret": hex.EncodeToString(relay.Credential(key, id, 1))}
	}
	cfg := M{"id": 1, "revision": "first", "listen": "127.0.0.1", "source": "127.0.0.1", "port": busy.Addr().(*net.TCPAddr).Port,
		"clients": []M{member(2, "127.0.0.1"), member(3, "127.0.0.1"), member(4, "192.0.2.2")}}
	if m.setup(context.Background(), cfg)["error"] == nil {
		t.Fatal("did not reject occupied port")
	}
	busy.Close()
	if result := m.setup(context.Background(), cfg); result["error"] != nil || result["bound_ip"] != "127.0.0.1" {
		t.Fatal(result)
	}
	request := func(node, credential int64) bool {
		conn, err := net.DialTimeout("tcp4", addr, time.Second)
		if err != nil {
			return false
		}
		defer conn.Close()
		conn.SetDeadline(time.Now().Add(3 * time.Second))
		got, err := relay.Request(conn, node, relay.Credential(key, credential, 1), body)
		return err == nil && bytes.Equal(got, response)
	}
	if !request(2, 2) || !request(3, 3) || request(2, 3) || request(4, 4) || posts.Load() != 2 {
		t.Fatal("shared port authorization")
	}
	if bin := os.Getenv("ICTL_RELAY_TEST_BINARY"); bin != "" {
		out := filepath.Join(dir, "reply")
		cmd := exec.Command(bin, "2:1@"+addr, out, "5")
		cmd.Env = append(os.Environ(), "ICTL_RELAY_KEY="+hex.EncodeToString(key))
		cmd.Stdin = bytes.NewReader(body)
		status, err := cmd.CombinedOutput()
		got, _ := os.ReadFile(out)
		if err != nil || string(status) != "200" || !bytes.Equal(got, response) {
			t.Fatalf("client: %v %s", err, status)
		}
	}
	ln := m.listener
	cfg["clients"] = []M{member(3, "127.0.0.1")}
	if m.setup(context.Background(), cfg)["error"] != nil || ln != m.listener || request(2, 2) || !request(3, 3) {
		t.Fatal("hot membership change")
	}
	m.setup(context.Background(), nil)
	if request(3, 3) {
		t.Fatal("disabled listener still reachable")
	}
}
