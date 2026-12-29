//go:build darwin

package macdesk

import (
	"context"
	"fmt"
	"log/slog"
	"maps"
	"net"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"golang.org/x/sys/unix"

	"omnichest3d/helper/internal/library"
	netshare "omnichest3d/helper/internal/share"
)

// resolveWait is what finding a server's addresses may take.
const resolveWait = 3 * time.Second

// mountTable is the mount table as this account can use it: without the
// shares other accounts opened (ours).
func mountTable() ([]mount, error) {
	mounts, err := allMounts()
	if err != nil {
		return nil, err
	}
	return ours(mounts, uint32(os.Getuid())), nil
}

// allMounts reads the whole mount table, every account's shares in it,
// without waiting on any mount (MNT_NOWAIT): a share whose server has
// gone answers nothing at all.
func allMounts() ([]mount, error) {
	n, err := unix.Getfsstat(nil, unix.MNT_NOWAIT)
	if err != nil {
		return nil, err
	}
	// Room for a share opened meanwhile.
	buf := make([]unix.Statfs_t, n+8)
	n, err = unix.Getfsstat(buf, unix.MNT_NOWAIT)
	if err != nil {
		return nil, err
	}
	mounts := make([]mount, 0, n)
	for _, s := range buf[:n] {
		mounts = append(mounts, mount{
			Point:  unix.ByteSliceToString(s.Mntonname[:]),
			FSType: unix.ByteSliceToString(s.Fstypename[:]),
			Source: unix.ByteSliceToString(s.Mntfromname[:]),
			Marked: s.Flags&unix.MNT_QUARANTINE != 0,
			Owner:  s.Owner,
		})
	}
	return mounts, nil
}

// shares is the book of shares seen open, read from its file once and
// written back when it changes; and the share being opened (open).
type shares struct {
	mu       sync.Mutex
	book     shareBook
	loaded   bool
	mounting sync.Mutex
}

// seen reads the mount table, notes the shares open in it, and gives the
// table and the book as they are now.
func (s *shares) seen() ([]mount, shareBook) {
	mounts, err := mountTable()
	if err != nil {
		slog.Warn("the mount table could not be read", "error", err)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	path := filepath.Join(DataDir(), bookName)
	if !s.loaded {
		s.book, s.loaded = loadBook(path), true
	}
	if s.book.note(mounts) {
		if err := saveBook(path, s.book); err != nil {
			slog.Warn("the shares seen open could not be kept", "error", err)
		}
	}
	return mounts, maps.Clone(s.book)
}

// MappedHosts is nothing on a Mac: the helper tries no share the server
// names by itself, and opens one only at the person's press.
func (d *Desktop) MappedHosts() []string { return nil }

// SearchLibrary looks for the library among the shares open now (search).
// The share the server names is not opened here: that is the person's
// *Open the share*, offered when this finds nothing.
func (d *Desktop) SearchLibrary(ctx context.Context, serverRoot, _ string, samples [][]string) *library.Match {
	mounts, _ := d.shares.seen()
	return search(ctx, mounts, serverRoot, samples)
}

// ShareOf is the share a saved folder is on, and the folder it begins
// at, whether it is open now or was when last seen (shareOf).
func (d *Desktop) ShareOf(folder string) (string, string) {
	mounts, book := d.shares.seen()
	return shareOf(mounts, book, folder)
}

// OpenShare opens the share at `address` (open), macOS asking for a
// password where the keychain has none; an error when macOS could not
// open it, or ctx ended first - while macOS still waits for a password,
// say, which it then goes on waiting for.
func (d *Desktop) OpenShare(ctx context.Context, address string) (string, error) {
	type opened struct {
		point string
		err   error
	}
	done := make(chan opened, 1)
	go func() {
		point, err := d.shares.open(address, true)
		done <- opened{point, err}
	}()
	select {
	case <-ctx.Done():
		return "", fmt.Errorf("%s did not open: %w", address, ctx.Err())
	case result := <-done:
		return result.point, result.err
	}
}

// open opens the share at `address` (netfsMount), by the name and
// account it was last seen open under (opening), and gives the folder it
// opened at once the mount table has it; at once where it is open
// already. One share is opened at a time, so the person's *Open the
// share* and the helper's own at its start (ReopenShares) never open one
// share twice.
func (s *shares) open(address string, ask bool) (string, error) {
	a, ok := netshare.Parse(address)
	if !ok {
		return "", fmt.Errorf("%q is not a share's address", address)
	}
	s.mounting.Lock()
	defer s.mounting.Unlock()
	mounts, book := s.seen()
	if point := mountOf(mounts, a); point != "" {
		return point, nil
	}
	as, user := opening(book, a, sameServer)
	if point := mountOf(mounts, as); point != "" {
		return point, nil
	}
	target := shareURL(as, user)
	slog.Info("opening a share", "share", target, "asking", ask)
	point, err := netfsMount(target, user, ask)
	if err != nil {
		return "", fmt.Errorf("macOS did not open %s: %w", a.URL(), err)
	}
	mounts, _ = s.seen()
	if point := mountOf(mounts, as); point != "" {
		slog.Info("the share opened", "share", a.URL(), "folder", point)
		return point, nil
	}
	return "", fmt.Errorf("%s opened at %s, which the mount table does not list", a.URL(), point)
}

// ReopenShares opens again, in the background and asking nothing, each
// share one of `folders` - the libraries' folders - is on and that is
// not open, as the helper starts (reopen.go): from the keychain, a share
// at a time, tried again for a while where the network is not up yet.
func (d *Desktop) ReopenShares(folders []string) {
	mounts, book := d.shares.seen()
	for _, address := range sharesToReopen(mounts, book, folders) {
		go func() {
			slog.Info("opening a library's share again", "share", address)
			var point string
			tries, err := keepTrying(func() error {
				var err error
				point, err = d.shares.open(address, false)
				return err
			}, reopenWaits, time.Sleep)
			if err != nil {
				slog.Warn("a library's share was left closed: Open the share opens it when a model is opened",
					"share", address, "tries", tries, "error", err)
				return
			}
			slog.Info("a library's share is open again", "share", address, "folder", point, "tries", tries)
		}()
	}
}

// sameServer is whether two names are one server's - the same name, or
// names that resolve to an address in common - asked only when opening a
// share, and given up on after a moment: tower and tower.home.
func sameServer(x, y string) bool {
	if strings.EqualFold(x, y) {
		return true
	}
	ctx, cancel := context.WithTimeout(context.Background(), resolveWait)
	defer cancel()
	xs, err := net.DefaultResolver.LookupHost(ctx, x)
	if err != nil {
		return false
	}
	ys, err := net.DefaultResolver.LookupHost(ctx, y)
	if err != nil {
		return false
	}
	for _, address := range xs {
		if slices.Contains(ys, address) {
			return true
		}
	}
	return false
}
