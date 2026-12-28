// zun-nri puts into a container's specification the things zun was asked
// for that the runtime interface has no field to carry: a limit on the
// number of processes, the size of /dev/shm, resource limits, in-memory
// mounts and an init process.
//
// It acts on a container only when zun has annotated it (see adjust.go),
// and it holds a lock on a state file for as long as it is registered with
// the runtime, which is how zun knows whether to accept those options.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"syscall"

	"github.com/containerd/nri/pkg/api"
	"github.com/containerd/nri/pkg/stub"
)

var version = "dev"

type plugin struct {
	initPath string
	// runtime is the only one to serve, by the name it gives itself; empty
	// for any.
	runtime string
}

// Configure is called once, as the runtime takes the plugin on. Two runtimes
// on one host listen at the same place unless told otherwise, and the one
// started last is the one found there: registered with the other, the plugin
// would say it is ready and never be shown a container of zun's.
func (p *plugin) Configure(_ context.Context, _, runtime, version string) (stub.EventMask, error) {
	if p.runtime != "" && runtime != p.runtime {
		return 0, fmt.Errorf("the runtime at this socket is %s %s, and not %s", runtime, version, p.runtime)
	}
	return 0, nil
}

func (p *plugin) CreateContainer(_ context.Context, pod *api.PodSandbox, ctr *api.Container) (*api.ContainerAdjustment, []*api.ContainerUpdate, error) {
	adj, err := adjust(ctr, p.initPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "refused %s/%s: %v\n", pod.GetName(), ctr.GetName(), err)
		return nil, nil, err
	}
	if adj != nil {
		fmt.Printf("%s/%s: %s\n", pod.GetName(), ctr.GetName(), adj.Annotations[keyApplied])
	}
	return adj, nil, nil
}

// state is what the state file says while the lock on it is held.
type state struct {
	Version  string   `json:"version"`
	Features []string `json:"features"`
}

// hold writes the state file and locks it. The lock is what says the plugin
// is there: it goes when the process does, however it ends, so a file left
// behind by one that died says nothing.
func hold(path string, s state) (*os.File, error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return nil, err
	}
	f, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE, 0o644)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		f.Close()
		return nil, fmt.Errorf("%s is held by another zun-nri: %w", path, err)
	}
	body, _ := json.Marshal(s)
	if err := f.Truncate(0); err != nil {
		f.Close()
		return nil, err
	}
	if _, err := f.WriteAt(append(body, '\n'), 0); err != nil {
		f.Close()
		return nil, err
	}
	return f, nil
}

func main() {
	var (
		name      = flag.String("name", "zun", "the name to register under")
		idx       = flag.String("idx", "10", "where among the plugins to be called, two digits")
		socket    = flag.String("socket", "", "the runtime's NRI socket, if not the usual one")
		stateFile = flag.String("state-file", "/run/zun-nri/state", "the file to hold while registered")
		runtime   = flag.String("runtime", "", "the only runtime to serve, as it names itself (containerd, cri-o); any if empty")
		initPath  = flag.String("init", "", "a statically linked init on this host to give containers that ask for one")
		showVer   = flag.Bool("version", false, "print the version and exit")
	)
	flag.Parse()
	if *showVer {
		fmt.Println(version)
		return
	}

	s := state{Version: version}
	p := &plugin{runtime: *runtime}
	for _, f := range features {
		if f == "init" {
			if *initPath == "" {
				continue
			}
			if info, err := os.Stat(*initPath); err != nil || !info.Mode().IsRegular() {
				fmt.Fprintf(os.Stderr, "no init at %s, so none is offered\n", *initPath)
				continue
			}
			p.initPath = *initPath
		}
		s.Features = append(s.Features, f)
	}

	// The runtime going away ends the process, and with it the lock:
	// whatever restarts this registers again or says why it could not.
	opts := []stub.Option{
		stub.WithPluginName(*name),
		stub.WithPluginIdx(*idx),
		stub.WithOnClose(func() {
			fmt.Fprintln(os.Stderr, "the runtime closed the connection")
			os.Exit(1)
		}),
	}
	if *socket != "" {
		opts = append(opts, stub.WithSocketPath(*socket))
	}
	st, err := stub.New(p, opts...)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	ctx := context.Background()
	if err := st.Start(ctx); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	held, err := hold(*stateFile, s)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	defer held.Close()
	fmt.Printf("zun-nri %s registered as %s-%s, offering %v\n", version, *idx, *name, s.Features)
	st.Wait()
	os.Exit(1)
}
