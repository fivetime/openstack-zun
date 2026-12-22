package main

import (
	"encoding/json"
	"fmt"
	"path"
	"sort"
	"strconv"
	"strings"

	"github.com/containerd/nri/pkg/api"
)

// What zun asks for, as annotations on the container. The runtime interface
// has no field for any of these, so zun writes them down and this plugin
// puts them into the container's specification.
const (
	prefix     = "zun.openstack.org/nri."
	keyPids    = prefix + "pids-limit" // a count
	keyShm     = prefix + "shm-size"   // bytes
	keyUlimits = prefix + "ulimits"    // [{"name":"nofile","soft":1,"hard":2}]
	keyTmpfs   = prefix + "tmpfs"      // {"/path":"options"}
	keyInit    = prefix + "init"       // "true"

	// keyApplied is written into the specification with the names of
	// what was done, so that zun can tell a container this plugin has
	// seen from one made while it was away.
	keyApplied = prefix + "applied"

	// initDest is where the init is found inside the container.
	initDest = "/sbin/zun-init"
	shmDest  = "/dev/shm"
)

// features are the names zun knows these by, in the order `applied` lists
// them.
var features = []string{"init", "pids-limit", "shm-size", "tmpfs", "ulimits"}

// rlimits are the limits a container may be given, by the names docker uses.
var rlimits = map[string]bool{
	"as": true, "core": true, "cpu": true, "data": true, "fsize": true,
	"locks": true, "memlock": true, "msgqueue": true, "nice": true,
	"nofile": true, "nproc": true, "rss": true, "rtprio": true,
	"rttime": true, "sigpending": true, "stack": true,
}

// tmpfsFlags are the mount flags a tmpfs may be given, and tmpfsValues the
// options that take a value. Anything else is refused: an option this does
// not know could be one that means something to the kernel it should not.
var tmpfsFlags = map[string]bool{
	"ro": true, "rw": true, "exec": true, "noexec": true, "suid": true,
	"nosuid": true, "dev": true, "nodev": true, "sync": true, "async": true,
	"dirsync": true, "atime": true, "noatime": true, "diratime": true,
	"nodiratime": true, "relatime": true, "norelatime": true,
	"strictatime": true, "nostrictatime": true,
}

var tmpfsValues = map[string]bool{
	"size": true, "mode": true, "uid": true, "gid": true,
	"nr_inodes": true, "nr_blocks": true,
}

type ulimit struct {
	Name string `json:"name"`
	Soft int64  `json:"soft"`
	Hard int64  `json:"hard"`
}

// adjust turns what a container's annotations ask for into the changes to
// its specification. Nothing asked for is nil, and so is no change at all:
// a container that is not zun's is not touched.
//
// Anything asked for that cannot be done is an error, which refuses the
// container: one that asked for a limit and ran without it has nothing to
// tell it so.
func adjust(ctr *api.Container, initPath string) (*api.ContainerAdjustment, error) {
	asked := ctr.GetAnnotations()
	adj := &api.ContainerAdjustment{}
	var done []string

	if v, ok := asked[keyInit]; ok {
		on, err := strconv.ParseBool(v)
		if err != nil {
			return nil, fmt.Errorf("%s: %q is neither true nor false", keyInit, v)
		}
		if on {
			if initPath == "" {
				return nil, fmt.Errorf("%s: this host has no init to give a container", keyInit)
			}
			adj.AddMount(&api.Mount{
				Destination: initDest,
				Type:        "bind",
				Source:      initPath,
				Options:     []string{"bind", "ro"},
			})
			adj.SetArgs(append([]string{initDest, "--"}, ctr.GetArgs()...))
			done = append(done, "init")
		}
	}

	if v, ok := asked[keyPids]; ok {
		n, err := strconv.ParseInt(v, 10, 64)
		if err != nil || n <= 0 {
			return nil, fmt.Errorf("%s: %q is not a number of processes", keyPids, v)
		}
		adj.SetLinuxPidLimits(n)
		done = append(done, "pids-limit")
	}

	if v, ok := asked[keyShm]; ok {
		n, err := strconv.ParseInt(v, 10, 64)
		if err != nil || n <= 0 {
			return nil, fmt.Errorf("%s: %q is not a size in bytes", keyShm, v)
		}
		// Only the mount the runtime made for the sandbox is replaced.
		// Anything else at /dev/shm is a volume somebody asked for.
		for _, m := range ctr.GetMounts() {
			if m.GetDestination() != shmDest {
				continue
			}
			if m.GetType() != "bind" || path.Base(m.GetSource()) != "shm" {
				return nil, fmt.Errorf("%s: %s is a volume, which has the size it was made with", keyShm, shmDest)
			}
		}
		adj.RemoveMount(shmDest)
		adj.AddMount(&api.Mount{
			Destination: shmDest,
			Type:        "tmpfs",
			Source:      "shm",
			Options: []string{"nosuid", "nodev", "noexec", "mode=1777",
				"size=" + strconv.FormatInt(n, 10)},
		})
		done = append(done, "shm-size")
	}

	if v, ok := asked[keyTmpfs]; ok {
		var mounts map[string]string
		if err := json.Unmarshal([]byte(v), &mounts); err != nil {
			return nil, fmt.Errorf("%s: %v", keyTmpfs, err)
		}
		if len(mounts) == 0 {
			return nil, fmt.Errorf("%s: names no path", keyTmpfs)
		}
		dests := make([]string, 0, len(mounts))
		for dest := range mounts {
			dests = append(dests, dest)
		}
		sort.Strings(dests)
		for _, dest := range dests {
			options, err := tmpfsOptions(dest, mounts[dest])
			if err != nil {
				return nil, fmt.Errorf("%s: %v", keyTmpfs, err)
			}
			adj.AddMount(&api.Mount{
				Destination: dest,
				Type:        "tmpfs",
				Source:      "tmpfs",
				Options:     options,
			})
		}
		done = append(done, "tmpfs")
	}

	if v, ok := asked[keyUlimits]; ok {
		var limits []ulimit
		if err := json.Unmarshal([]byte(v), &limits); err != nil {
			return nil, fmt.Errorf("%s: %v", keyUlimits, err)
		}
		if len(limits) == 0 {
			return nil, fmt.Errorf("%s: names no limit", keyUlimits)
		}
		for _, l := range limits {
			if !rlimits[l.Name] {
				return nil, fmt.Errorf("%s: %q is not a limit", keyUlimits, l.Name)
			}
			if l.Soft < 0 || l.Hard < 0 || l.Soft > l.Hard {
				return nil, fmt.Errorf("%s: %s wants 0 <= soft <= hard, not %d and %d",
					keyUlimits, l.Name, l.Soft, l.Hard)
			}
			adj.AddRlimit("RLIMIT_"+strings.ToUpper(l.Name), uint64(l.Hard), uint64(l.Soft))
		}
		done = append(done, "ulimits")
	}

	if len(done) == 0 {
		return nil, nil
	}
	sort.Strings(done)
	adj.AddAnnotation(keyApplied, strings.Join(done, ","))
	return adj, nil
}

// tmpfsOptions checks one tmpfs and gives the options to mount it with:
// what was asked for, then docker's defaults for whatever was not said.
func tmpfsOptions(dest, asked string) ([]string, error) {
	if !path.IsAbs(dest) || path.Clean(dest) != dest || dest == "/" {
		return nil, fmt.Errorf("%q is not a path a tmpfs can go at", dest)
	}
	if dest == shmDest {
		return nil, fmt.Errorf("%s has a size of its own to ask for", shmDest)
	}
	var options []string
	said := map[string]bool{}
	for _, o := range strings.Split(asked, ",") {
		if o == "" {
			continue
		}
		name, _, valued := strings.Cut(o, "=")
		if valued && !tmpfsValues[name] || !valued && !tmpfsFlags[name] {
			return nil, fmt.Errorf("%q is not an option a tmpfs at %s can have", o, dest)
		}
		options = append(options, o)
		said[strings.TrimPrefix(name, "no")] = true
	}
	for _, o := range []string{"noexec", "nosuid", "nodev"} {
		if !said[strings.TrimPrefix(o, "no")] {
			options = append(options, o)
		}
	}
	return options, nil
}
