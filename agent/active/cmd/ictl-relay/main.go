// One-shot client for the passive agent. Reads only the sealed request on stdin.
package main

import (
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/moran1024a/iptables-control/agent/active/relay"
)

func run(args []string) error {
	bad := errors.New("中继接入参数无效")
	if len(args) != 3 {
		return bad
	}
	ids, address, _ := strings.Cut(args[0], "@")
	first, second, _ := strings.Cut(ids, ":")
	node, e1 := strconv.ParseInt(first, 10, 64)
	via, e2 := strconv.ParseInt(second, 10, 64)
	target, e3 := netip.ParseAddrPort(address)
	key, e4 := hex.DecodeString(os.Getenv("ICTL_RELAY_KEY"))
	limit, e5 := strconv.Atoi(args[2])
	if e1 != nil || e2 != nil || e3 != nil || e4 != nil || e5 != nil || node <= 0 || via <= 0 || node == via ||
		!target.Addr().Is4() || target.Port() == 0 || len(key) != 32 || limit < 1 || limit > 120 {
		return bad
	}
	data, err := io.ReadAll(io.LimitReader(os.Stdin, relay.MaxRequest+1))
	if err != nil {
		return err
	}
	deadline := time.Now().Add(time.Duration(limit) * time.Second)
	dialer := net.Dialer{Timeout: 5 * time.Second, Deadline: deadline}
	conn, err := dialer.Dial("tcp4", address)
	if err != nil {
		return err
	}
	defer conn.Close()
	if err = conn.SetDeadline(deadline); err != nil {
		return err
	}
	response, err := relay.Request(conn, node, relay.Credential(key, node, via), data)
	if err != nil {
		return err
	}
	return os.WriteFile(args[1], response, 0600)
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "管理中继请求失败，未回退直连。", err)
		os.Exit(1)
	}
	fmt.Print("200")
}
