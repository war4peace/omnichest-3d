// Package library works out where this computer sees the server's
// library, or its download folder (architecture.md, "The helper").
//
// The server cannot check a path on the client, which is the whole
// reason this is done here: the helper is given a few folders that do
// exist in the library, tries the places the library could be, and only
// keeps one where those folders are really there.
package library

import (
	"context"
	"sort"
	"strings"
	"sync"
	"time"

	"omnichest3d/helper/internal/winpath"
)

// Drive is one network drive this computer has mapped.
type Drive struct {
	// Letter is "V:".
	Letter string
	// UNC is what it is mapped to, "\\tower\software".
	UNC string
}

// Env is what the search needs from Windows.
type Env interface {
	Drives() []Drive
	// Exists must give up when the context is done: an unreachable share
	// can hold a call for tens of seconds. A file counts as a folder does:
	// a library is looked for by its packs' folders, the download folder by
	// the files waiting in it.
	Exists(ctx context.Context, path string) bool
}

// Match is a folder that was tried.
type Match struct {
	// Path is the folder as it will be shown.
	Path string
	// UNC is the same folder in \\host\share form, when there is one.
	UNC string
	// Found is how many of the samples were there, out of Of.
	Found int
	Of    int
}

// Local is the path to open files through.
func (m Match) Local() string {
	if m.UNC != "" {
		return m.UNC
	}
	return m.Path
}

const (
	// howManyProbes is the most folders tried at once. Each is a network
	// round trip.
	howManyProbes = 8
	// probeTimeout is what one folder may cost. A share that is mapped
	// but unreachable answers nothing at all, and without a limit of its
	// own it would hold the whole search.
	probeTimeout = 4 * time.Second
)

// probe asks whether one sample is there, and gives up by itself.
func probe(ctx context.Context, env Env, path string) bool {
	probeCtx, cancel := context.WithTimeout(ctx, probeTimeout)
	defer cancel()
	return env.Exists(probeCtx, path)
}

// Candidates are the folders the library could be at, in the order they
// are worth trying: mapped drives first, because that is what the user
// sees, then the shares behind them, then `shares` - the share the
// server says the library is on, \\tower\Software, which Windows opens
// with the person's own sign-in when no drive is mapped to it.
//
// The server's root is cut from the right: /mnt/nas/shared/
// 3DPrinting/Models is tried as ...\3DPrinting\Models, then
// ...\Models, and so on, which is how V:\3DPrinting\Models is found.
func Candidates(serverRoot string, drives []Drive, shares ...string) []string {
	segments := splitServerPath(serverRoot)
	var roots []string
	hosts := map[string]bool{}
	for _, drive := range drives {
		if drive.Letter != "" {
			roots = append(roots, strings.TrimRight(drive.Letter, `\`)+`\`)
		}
	}
	for _, drive := range drives {
		if host, share, _, ok := winpath.SplitUNC(drive.UNC); ok {
			roots = append(roots, `\\`+host+`\`+share)
			hosts[host] = true
		}
	}
	for _, unc := range shares {
		if host, share, _, ok := winpath.SplitUNC(unc); ok {
			roots = append(roots, `\\`+host+`\`+share)
		}
	}
	var out []string
	seen := map[string]bool{}
	add := func(path string) {
		key := strings.ToLower(winpath.Clean(path))
		if key == "" || seen[key] {
			return
		}
		seen[key] = true
		out = append(out, winpath.Clean(path))
	}
	for _, root := range roots {
		// The deepest tail first: V:\3DPrinting\Models before V:\Models.
		for start := 0; start <= len(segments); start++ {
			add(winpath.Join(root, segments[start:]...))
		}
	}
	// A share named after one of the server's own folders, which is how
	// \\tower\stl_lib matches /mnt/nas/stl_lib.
	var hostNames []string
	for host := range hosts {
		hostNames = append(hostNames, host)
	}
	sort.Strings(hostNames)
	for _, host := range hostNames {
		for i, segment := range segments {
			add(winpath.Join(`\\`+host+`\`+segment, segments[i+1:]...))
		}
	}
	return out
}

func splitServerPath(serverRoot string) []string {
	var out []string
	for _, part := range strings.Split(strings.ReplaceAll(serverRoot, `\`, "/"), "/") {
		if part != "" {
			out = append(out, part)
		}
	}
	return out
}

// Check counts how many of the samples are under local.
func Check(ctx context.Context, env Env, local string, samples [][]string) Match {
	match := Match{Path: winpath.Clean(local), Of: len(samples)}
	for _, sample := range samples {
		if ctx.Err() != nil {
			break
		}
		if probe(ctx, env, winpath.Join(local, sample...)) {
			match.Found++
		}
	}
	return match
}

// Search looks for the library. It returns the best folder found, or
// nil when none of the candidates holds any of the samples.
func Search(ctx context.Context, env Env, serverRoot string, samples [][]string, shares ...string) *Match {
	if len(samples) == 0 {
		return nil
	}
	drives := env.Drives()
	candidates := Candidates(serverRoot, drives, shares...)
	if len(candidates) == 0 {
		return nil
	}

	// The first sample decides which candidates are worth a closer look;
	// probing them all at once keeps one dead share from costing the
	// whole search.
	type hit struct {
		index int
		path  string
	}
	hits := make([]hit, 0, len(candidates))
	var mu sync.Mutex
	var wg sync.WaitGroup
	work := make(chan int)
	for i := 0; i < howManyProbes; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for index := range work {
				path := candidates[index]
				if probe(ctx, env, winpath.Join(path, samples[0]...)) {
					mu.Lock()
					hits = append(hits, hit{index, path})
					mu.Unlock()
				}
			}
		}()
	}
	for i := range candidates {
		select {
		case work <- i:
		case <-ctx.Done():
		}
	}
	close(work)
	wg.Wait()
	if len(hits) == 0 {
		return nil
	}
	sort.Slice(hits, func(i, j int) bool { return hits[i].index < hits[j].index })

	best := Match{}
	for _, h := range hits {
		if ctx.Err() != nil {
			break
		}
		match := Check(ctx, env, h.path, samples)
		match.UNC = UNCFor(match.Path, drives)
		if match.Found > best.Found {
			best = match
		}
		if best.Found == best.Of {
			break
		}
	}
	if best.Found == 0 {
		// The search ran out of time while counting, but the first
		// sample was there: that folder is still the best answer, and
		// the user is asked to confirm it anyway.
		best = Match{Path: hits[0].path, Found: 1, Of: len(samples)}
		best.UNC = UNCFor(best.Path, drives)
	}
	return &best
}

// UNCFor turns a path on a mapped drive into its \\host\share form, or
// returns "" when it is not on one.
func UNCFor(path string, drives []Drive) string {
	path = winpath.Clean(path)
	for _, drive := range drives {
		letter := strings.TrimRight(drive.Letter, `\`)
		if letter == "" || drive.UNC == "" {
			continue
		}
		if len(path) >= 2 && strings.EqualFold(path[:2], letter) {
			rest := strings.TrimLeft(path[2:], `\`)
			return winpath.Join(drive.UNC, splitWindowsPath(rest)...)
		}
	}
	return ""
}

func splitWindowsPath(path string) []string {
	var out []string
	for _, part := range strings.Split(path, `\`) {
		if part != "" {
			out = append(out, part)
		}
	}
	return out
}
