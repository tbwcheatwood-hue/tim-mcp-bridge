package main

import "testing"

func TestGreeting(t *testing.T) {
	if got := greeting(); got != "go fixture ok" {
		t.Fatalf("unexpected greeting: %q", got)
	}
}
