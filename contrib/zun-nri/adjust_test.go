package main

import (
	"reflect"
	"strings"
	"testing"

	"github.com/containerd/nri/pkg/api"
)

func ctr(annotations map[string]string) *api.Container {
	return &api.Container{
		Name:        "c",
		Annotations: annotations,
		Args:        []string{"sleep", "60"},
		Mounts: []*api.Mount{{
			Destination: "/dev/shm",
			Type:        "bind",
			Source:      "/run/containerd/io.containerd.grpc.v1.cri/sandboxes/abc/shm",
			Options:     []string{"rbind", "rw"},
		}},
	}
}

func mountAt(adj *api.ContainerAdjustment, dest string) *api.Mount {
	for _, m := range adj.GetMounts() {
		if m.Destination == dest {
			return m
		}
	}
	return nil
}

func TestNothingAskedNothingDone(t *testing.T) {
	adj, err := adjust(ctr(map[string]string{"other": "x"}), "/opt/init")
	if err != nil || adj != nil {
		t.Fatalf("want no adjustment, got %v, %v", adj, err)
	}
}

func TestPidsLimit(t *testing.T) {
	adj, err := adjust(ctr(map[string]string{keyPids: "40"}), "")
	if err != nil {
		t.Fatal(err)
	}
	if got := adj.GetLinux().GetResources().GetPids().GetLimit(); got != 40 {
		t.Fatalf("pids limit %d", got)
	}
	if adj.Annotations[keyApplied] != "pids-limit" {
		t.Fatalf("applied %q", adj.Annotations[keyApplied])
	}
}

func TestPidsLimitRefusesWhatIsNotACount(t *testing.T) {
	for _, v := range []string{"0", "-1", "many", ""} {
		if _, err := adjust(ctr(map[string]string{keyPids: v}), ""); err == nil {
			t.Fatalf("%q accepted", v)
		}
	}
}

func TestShmSizeReplacesTheSandboxMount(t *testing.T) {
	adj, err := adjust(ctr(map[string]string{keyShm: "134217728"}), "")
	if err != nil {
		t.Fatal(err)
	}
	if mountAt(adj, api.MarkForRemoval("/dev/shm")) == nil {
		t.Fatal("the sandbox's /dev/shm is not removed")
	}
	m := mountAt(adj, "/dev/shm")
	if m == nil || m.Type != "tmpfs" {
		t.Fatalf("no tmpfs at /dev/shm: %v", m)
	}
	if !strings.Contains(strings.Join(m.Options, ","), "size=134217728") {
		t.Fatalf("options %v", m.Options)
	}
}

func TestShmSizeLeavesAVolumeAlone(t *testing.T) {
	c := ctr(map[string]string{keyShm: "134217728"})
	c.Mounts[0].Source = "/var/lib/zun/volumes/data"
	if _, err := adjust(c, ""); err == nil {
		t.Fatal("a volume at /dev/shm was replaced")
	}
}

func TestUlimits(t *testing.T) {
	adj, err := adjust(ctr(map[string]string{
		keyUlimits: `[{"name":"nofile","soft":1024,"hard":2048}]`}), "")
	if err != nil {
		t.Fatal(err)
	}
	want := &api.POSIXRlimit{Type: "RLIMIT_NOFILE", Soft: 1024, Hard: 2048}
	got := adj.GetRlimits()
	if len(got) != 1 || got[0].Type != want.Type || got[0].Soft != 1024 ||
		got[0].Hard != 2048 {
		t.Fatalf("rlimits %v", got)
	}
}

func TestUlimitsRefused(t *testing.T) {
	for _, v := range []string{
		`[{"name":"nosuch","soft":1,"hard":1}]`,
		`[{"name":"nofile","soft":3,"hard":2}]`,
		`[{"name":"nofile","soft":-1,"hard":2}]`,
		`not json`,
		`[]`,
	} {
		if _, err := adjust(ctr(map[string]string{keyUlimits: v}), ""); err == nil {
			t.Fatalf("%s accepted", v)
		}
	}
}

func TestTmpfs(t *testing.T) {
	adj, err := adjust(ctr(map[string]string{
		keyTmpfs: `{"/scratch":"size=64m,exec","/run":""}`}), "")
	if err != nil {
		t.Fatal(err)
	}
	m := mountAt(adj, "/scratch")
	if m == nil || m.Type != "tmpfs" {
		t.Fatalf("no tmpfs at /scratch: %v", m)
	}
	if !reflect.DeepEqual(m.Options, []string{"size=64m", "exec", "nosuid", "nodev"}) {
		t.Fatalf("options %v", m.Options)
	}
	if m := mountAt(adj, "/run"); m == nil ||
		!reflect.DeepEqual(m.Options, []string{"noexec", "nosuid", "nodev"}) {
		t.Fatalf("defaults %v", m)
	}
}

func TestTmpfsRefused(t *testing.T) {
	for _, v := range []string{
		`{"relative":""}`,
		`{"/":""}`,
		`{"/a/../b":""}`,
		`{"/a":"bind"}`,
		`{"/a":"context=x"}`,
		`{"/dev/shm":""}`,
		`{}`,
	} {
		if _, err := adjust(ctr(map[string]string{keyTmpfs: v}), ""); err == nil {
			t.Fatalf("%s accepted", v)
		}
	}
}

func TestInit(t *testing.T) {
	adj, err := adjust(ctr(map[string]string{keyInit: "true"}), "/opt/zun-nri/init")
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(adj.GetArgs(), []string{initDest, "--", "sleep", "60"}) {
		t.Fatalf("args %v", adj.GetArgs())
	}
	m := mountAt(adj, initDest)
	if m == nil || m.Source != "/opt/zun-nri/init" || m.Type != "bind" {
		t.Fatalf("mount %v", m)
	}
}

func TestInitWithoutAnInitToGive(t *testing.T) {
	if _, err := adjust(ctr(map[string]string{keyInit: "true"}), ""); err == nil {
		t.Fatal("init accepted with nothing to run as one")
	}
}

func TestInitFalseAsksForNothing(t *testing.T) {
	adj, err := adjust(ctr(map[string]string{keyInit: "false"}), "/opt/init")
	if err != nil || adj != nil {
		t.Fatalf("got %v, %v", adj, err)
	}
}

func TestAppliedNamesEverythingDone(t *testing.T) {
	adj, err := adjust(ctr(map[string]string{
		keyPids: "10", keyShm: "1048576", keyInit: "true",
		keyTmpfs:   `{"/t":""}`,
		keyUlimits: `[{"name":"nproc","soft":5,"hard":5}]`}), "/opt/init")
	if err != nil {
		t.Fatal(err)
	}
	if got := adj.Annotations[keyApplied]; got != "init,pids-limit,shm-size,tmpfs,ulimits" {
		t.Fatalf("applied %q", got)
	}
}
