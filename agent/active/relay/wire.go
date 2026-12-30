// Package relay transports one existing, sealed v2 management message per TCP
// connection. Neither a destination nor HTTP headers are supplied by the peer.
package relay

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"time"
)

const MaxRequest = 8192
const MaxResponse = 8 << 20
const magic = "ICTL-R1"

var invalid = errors.New("中继请求无效或认证失败")

func mac(key []byte, parts ...[]byte) []byte {
	h := hmac.New(sha256.New, key)
	for _, part := range parts {
		h.Write(part)
	}
	return h.Sum(nil)
}

// Credential is specific to both ends and independent of the v2 envelope keys.
func Credential(key []byte, node, via int64) []byte {
	return mac(key, []byte(fmt.Sprintf("ictl-relay-v1:%d:%d", node, via)))
}

func writeFrame(w io.Writer, key, nonce, data []byte) error {
	size := binary.BigEndian.AppendUint32(nil, uint32(len(data)))
	for _, b := range [][]byte{size, mac(key, nonce, size, data), data} {
		if _, err := w.Write(b); err != nil {
			return err
		}
	}
	return nil
}

func readFrame(r io.Reader, key, nonce []byte, limit uint32) ([]byte, error) {
	var header [4 + sha256.Size]byte
	if _, err := io.ReadFull(r, header[:]); err != nil {
		return nil, err
	}
	size := binary.BigEndian.Uint32(header[:4])
	if size == 0 || size > limit {
		return nil, invalid
	}
	data := make([]byte, size)
	if _, err := io.ReadFull(r, data); err != nil {
		return nil, err
	}
	if !hmac.Equal(header[4:], mac(key, nonce, header[:4], data)) {
		return nil, invalid
	}
	return data, nil
}

// Both nonces are fresh. A recorded request cannot answer another challenge.
func Request(conn net.Conn, node int64, key, data []byte) ([]byte, error) {
	if len(data) == 0 || len(data) > MaxRequest || len(key) != 32 {
		return nil, invalid
	}
	hello := binary.BigEndian.AppendUint64([]byte(magic), uint64(node))
	var random [32]byte
	rand.Read(random[:])
	hello = append(hello, random[:]...)
	if _, err := conn.Write(hello); err != nil {
		return nil, err
	}
	var challenge [64]byte
	if _, err := io.ReadFull(conn, challenge[:]); err != nil {
		return nil, err
	}
	if !hmac.Equal(challenge[32:], mac(key, hello, challenge[:32])) {
		return nil, invalid
	}
	if err := writeFrame(conn, key, challenge[:32], data); err != nil {
		return nil, err
	}
	return readFrame(conn, key, random[:], MaxResponse)
}

func Serve(conn net.Conn, lookup func(int64) []byte, forward func(int64, []byte) ([]byte, error)) error {
	if err := conn.SetDeadline(time.Now().Add(5 * time.Second)); err != nil {
		return err
	}
	var hello [len(magic) + 8 + 32]byte
	if _, err := io.ReadFull(conn, hello[:]); err != nil {
		return err
	}
	if string(hello[:len(magic)]) != magic {
		return invalid
	}
	node := int64(binary.BigEndian.Uint64(hello[len(magic):]))
	key := lookup(node)
	if len(key) != 32 {
		return invalid
	}
	var nonce [32]byte
	rand.Read(nonce[:])
	if _, err := conn.Write(append(nonce[:], mac(key, hello[:], nonce[:])...)); err != nil {
		return err
	}
	request, err := readFrame(conn, key, nonce[:], MaxRequest)
	if err != nil {
		return err
	}
	if err = conn.SetDeadline(time.Now().Add(120 * time.Second)); err != nil {
		return err
	}
	response, err := forward(node, request)
	if err != nil {
		return err
	}
	if len(response) == 0 || len(response) > MaxResponse {
		return invalid
	}
	return writeFrame(conn, key, hello[len(magic)+8:], response)
}
