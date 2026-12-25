package nntppool

import (
	"context"
	"net"
	"testing"
	"time"
)

// A server that takes the connection and never greets must cost one ping its time limit, not block NewClient for good.
func TestPingEndsWhenTheServerNeverGreets(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = ln.Close() }()
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	done := make(chan PingResult, 1)
	go func() {
		done <- pingProvider(ctx, func(context.Context) (net.Conn, error) { return net.Dial("tcp", ln.Addr().String()) }, Auth{})
	}()
	select {
	case r := <-done:
		if r.Err == nil {
			t.Fatal("a server that never greeted passed its ping")
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the ping never came back")
	}
}
