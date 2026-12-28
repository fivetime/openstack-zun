package main

import (
	"context"
	"strings"
	"testing"
)

func TestOnlyTheRuntimeItIsForIsServed(t *testing.T) {
	for _, c := range []struct {
		wanted, found string
		served        bool
	}{
		{"containerd", "containerd", true},
		{"containerd", "cri-o", false},
		{"", "cri-o", true},
	} {
		p := &plugin{runtime: c.wanted}
		mask, err := p.Configure(context.Background(), "", c.found, "v1")
		if (err == nil) != c.served {
			t.Errorf("for %q, found %q: %v", c.wanted, c.found, err)
		}
		if mask != 0 {
			t.Errorf("mask %v: zero leaves the events to what is implemented", mask)
		}
		if err != nil && !strings.Contains(err.Error(), c.found) {
			t.Errorf("%v does not say what was found", err)
		}
	}
}
