package linuxdesk

import (
	"context"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"time"

	"omnichest3d/helper/internal/library"
)

const (
	// probeTimeout is what one folder may cost, and howManyProbes how
	// many are tried at once, as on Windows (internal/library): a share
	// that is mounted but unreachable answers nothing at all.
	probeTimeout  = 4 * time.Second
	howManyProbes = 8
)

func probe(ctx context.Context, path string) bool {
	probeCtx, cancel := context.WithTimeout(ctx, probeTimeout)
	defer cancel()
	return files{}.Exists(probeCtx, path)
}

// under joins a server's path segments to a folder, or says it would
// not stay under it: an empty segment, `.`, `..`, a slash or a NUL in one.
func under(folder string, segments []string) (string, bool) {
	for _, segment := range segments {
		if (paths{}).CheckSegment(segment) != nil {
			return "", false
		}
	}
	return paths{}.Join(folder, segments...), true
}

// checkFolder counts how many of the server's sample folders are under
// `folder`.
func checkFolder(ctx context.Context, folder string, samples [][]string) library.Match {
	match := library.Match{Path: filepath.Clean(folder), Of: len(samples)}
	for _, sample := range samples {
		if ctx.Err() != nil {
			break
		}
		if path, ok := under(match.Path, sample); ok && probe(ctx, path) {
			match.Found++
		}
	}
	return match
}

// listFolders names a folder's folders, giving up when the context
// does: listing a share Dolphin has open asks the server.
func listFolders(ctx context.Context, dir string) []string {
	answer := make(chan []string, 1)
	go func() {
		entries, err := os.ReadDir(dir)
		if err != nil {
			answer <- nil
			return
		}
		var names []string
		for _, entry := range entries {
			if entry.IsDir() {
				names = append(names, entry.Name())
			}
		}
		answer <- names
	}()
	listCtx, cancel := context.WithTimeout(ctx, probeTimeout)
	defer cancel()
	select {
	case names := <-answer:
		return names
	case <-listCtx.Done():
		return nil
	}
}

// search finds the folder this computer sees the server's library
// `serverRoot` at, among the shares in `mounts`, as Windows' does among
// its drives (library.Search): the first sample decides which candidates
// are worth a closer look, all at once, so one dead share does not cost
// the whole search; then those are counted in order, the first with the
// most samples winning. nil when no candidate holds the first sample.
func search(ctx context.Context, mounts []mount, serverRoot string, samples [][]string) *library.Match {
	if len(samples) == 0 {
		return nil
	}
	shares := shareFolders(mounts, func(dir string) []string { return listFolders(ctx, dir) })
	found := candidates(serverRoot, shares)
	if len(found) == 0 {
		return nil
	}
	type hit struct {
		index int
		path  string
	}
	var hits []hit
	var mu sync.Mutex
	var wg sync.WaitGroup
	work := make(chan int)
	for range howManyProbes {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for index := range work {
				if path, ok := under(found[index], samples[0]); ok && probe(ctx, path) {
					mu.Lock()
					hits = append(hits, hit{index, found[index]})
					mu.Unlock()
				}
			}
		}()
	}
	for i := range found {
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
	best := library.Match{}
	for _, h := range hits {
		if ctx.Err() != nil {
			break
		}
		if match := checkFolder(ctx, h.path, samples); match.Found > best.Found {
			best = match
		}
		if best.Found == best.Of {
			break
		}
	}
	if best.Found == 0 {
		// Out of time while counting, but the first sample was there.
		best = library.Match{Path: hits[0].path, Found: 1, Of: len(samples)}
	}
	return &best
}
