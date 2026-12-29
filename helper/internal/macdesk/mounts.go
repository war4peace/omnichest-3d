package macdesk

import (
	"context"
	"net/url"
	"path/filepath"
	"sort"
	"strings"
	"sync"

	"omnichest3d/helper/internal/library"
	netshare "omnichest3d/helper/internal/share"
)

// Finding the library on a Mac: the shares this Mac has open, read from the
// mount table, each tried with the tail of the server's path, as Windows
// tries its mapped drives and Linux its mounts. A Mac mounts a share at a
// folder of its own, /Volumes/Software, which the table names, so nothing
// is ever listed to find one; and every folder is only checked to be there,
// which never brings macOS's network-volume question up (check.go). Copied
// from linuxdesk's, for the reason files.go gives.

// howManyProbes is how many candidates are tried at once, as on Windows
// and Linux.
const howManyProbes = 8

// mount is one entry of the mount table, as far as finding a share needs
// it: where it is, what kind it is, and what it is of -
// //editor@tower.home/Software for one Finder opened.
type mount struct {
	Point  string
	FSType string
	Source string
	// Marked is a share opened by its address (`open smb://…`, a login
	// item, a link), which macOS marks as downloaded, every file on it
	// with it (the mount's "quarantine"): marked.go says what that costs.
	// A share clicked in Finder's sidebar, and one NetFS opens, as Open
	// the share does, are not marked.
	Marked bool
	// Owner is the account that opened it, by its number (uid).
	Owner uint32
}

// heldElsewhere is why `files` cannot be handed to an app, in the words
// the person reads after "the slicer did not start", or "" when they
// can. macOS hands an app a file on a share only from the copy at the
// share's own folder, /Volumes/Software. While another account has that
// folder, this account's own copy, /Volumes/Software-1, gives an app
// nothing (measured on the test Mac): PrusaSlicer came up as its G-code
// Viewer, empty, and OrcaSlicer stayed on its Home tab. `mounts` is the
// whole table, every account's shares in it; `uid` is this account.
func heldElsewhere(files []string, mounts []mount, uid uint32) string {
	mine := ours(mounts, uid)
	for _, file := range files {
		var holder mount
		for _, m := range mine {
			if within(filepath.Clean(file), filepath.Clean(m.Point)) && len(m.Point) > len(holder.Point) {
				holder = m
			}
		}
		_, a, ok := smbShare(holder)
		if !ok || strings.EqualFold(filepath.Clean(holder.Point), filepath.Join("/Volumes", a.Name)) {
			continue
		}
		for _, m := range mounts {
			if _, b, ok := smbShare(m); ok && m.Owner != uid && b.Is(a) {
				return "Another account has a handle on " + a.URL() + " share. " +
					"Close the share in that account, or restart, then open the model again."
			}
		}
	}
	return ""
}

// ours is the mounts in `mounts` this account can use: every one but an
// SMB share another account opened. macOS opens a share for the account
// that asks, signed in as that account, and lets only it in: another
// account's share sits in /Volumes and in the mount table all the same,
// drwx------ and its own. A share stays theirs after they log out, too,
// where macOS leaves it open (seen on the test Mac). Such a share is
// closed, as far as this account goes: Open the share opens its own,
// which macOS puts beside it, /Volumes/Software-1, though slicers get
// nothing from that copy while theirs is open (heldElsewhere).
func ours(mounts []mount, uid uint32) []mount {
	kept := make([]mount, 0, len(mounts))
	for _, m := range mounts {
		if m.FSType == "smbfs" && m.Owner != uid {
			continue
		}
		kept = append(kept, m)
	}
	return kept
}

// network is what macOS mounts a share as.
var network = map[string]bool{"smbfs": true, "nfs": true}

// smbShare reads an SMB mount's source, //editor@tower.home/Software:
// the user it was opened as, which may be "", and the share. Finder
// writes a character a URL cannot hold as %XX.
func smbShare(m mount) (user string, a netshare.Address, ok bool) {
	if m.FSType != "smbfs" {
		return "", netshare.Address{}, false
	}
	rest, found := strings.CutPrefix(m.Source, "//")
	if !found {
		return "", netshare.Address{}, false
	}
	if at := strings.LastIndexByte(rest, '@'); at >= 0 {
		user, rest = rest[:at], rest[at+1:]
		if unescaped, err := url.PathUnescape(user); err == nil {
			user = unescaped
		}
		// A domain before the user, DOMAIN;user, is the sign-in's
		// business, not the share's; so is what follows a colon, which a
		// guest's share shows, //GUEST:@tower/Public.
		if semi := strings.LastIndexByte(user, ';'); semi >= 0 {
			user = user[semi+1:]
		}
		user, _, _ = strings.Cut(user, ":")
	}
	if unescaped, err := url.PathUnescape(rest); err == nil {
		rest = unescaped
	}
	a, ok = netshare.Parse("smb://" + rest)
	return user, a, ok
}

// shareFolders are the folders the shares in the table begin at, in the
// table's order.
func shareFolders(mounts []mount) []string {
	var folders []string
	for _, m := range mounts {
		if network[m.FSType] && m.Point != "" {
			folders = append(folders, m.Point)
		}
	}
	return folders
}

// candidates are the folders the library could be at: each share's
// folder with the server's path cut from the left, deepest first, so the
// server's /mnt/nas/shared/3DPrinting/Models is tried as
// /Volumes/Software/3DPrinting/Models before /Volumes/Software/Models and
// the share itself - a share being some folder of the server's own.
func candidates(serverRoot string, shares []string) []string {
	var segments []string
	for _, part := range strings.Split(serverRoot, "/") {
		if part != "" && part != "." && part != ".." {
			segments = append(segments, part)
		}
	}
	seen := map[string]bool{}
	var out []string
	for _, share := range shares {
		for start := 0; start <= len(segments); start++ {
			path := filepath.Join(append([]string{share}, segments[start:]...)...)
			if !seen[path] {
				seen[path] = true
				out = append(out, path)
			}
		}
	}
	return out
}

// search finds the folder this Mac sees the server's library
// `serverRoot` at, among the shares in `mounts`, as Windows' does among
// its drives (library.Search): the first sample decides which candidates
// are worth a closer look, all at once, so one dead share does not cost
// the whole search; then those are counted in order, the first with the
// most samples winning. nil when no candidate holds the first sample.
func search(ctx context.Context, mounts []mount, serverRoot string, samples [][]string) *library.Match {
	if len(samples) == 0 {
		return nil
	}
	found := candidates(serverRoot, shareFolders(mounts))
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
