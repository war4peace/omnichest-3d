package macdesk

import (
	"maps"
	"net/url"
	"path/filepath"
	"slices"
	"strings"

	netshare "omnichest3d/helper/internal/share"
)

// Which share a library's folder is on, and opening it again. A share Finder
// opened is a folder of /Volumes named after the share, and the mount table says
// which server and share it is - while it is open. After a restart it is not, and
// its folder has gone with it, which is when the helper needs to know. So the
// helper keeps what it saw, each share's folder and what it was of, in a file of
// its own (book.go), and answers from that while the share is closed.

// shareBook is the shares seen open: each one's folder, /Volumes/Software,
// and its mount's source, //editor@tower.home/Software.
type shareBook map[string]string

// note adds the SMB shares in `mounts` to the book, and says whether
// that changed it. A folder that held another share before holds this
// one now; a share seen at another folder before keeps that line too,
// so a library saved under the old folder still says its share.
func (b shareBook) note(mounts []mount) bool {
	changed := false
	for _, m := range mounts {
		if _, _, ok := smbShare(m); !ok {
			continue
		}
		point := filepath.Clean(m.Point)
		if b[point] != m.Source {
			b[point] = m.Source
			changed = true
		}
	}
	return changed
}

// within is whether `folder` is `point` or inside it.
func within(folder, point string) bool {
	if folder == point || point == "/" {
		return true
	}
	return strings.HasPrefix(folder, point+"/")
}

// shareOf is the share `folder` is on, smb://server/share, and the
// folder the share begins at: from the mount it is in, when that is an
// SMB share; from the book, when nothing is mounted where the book's
// share was. "" for a folder on this Mac's own disks, on an NFS share,
// or on a share never seen open.
func shareOf(mounts []mount, book shareBook, folder string) (address, root string) {
	if folder == "" {
		return "", ""
	}
	folder = filepath.Clean(folder)
	var in mount
	for _, m := range mounts {
		point := filepath.Clean(m.Point)
		if within(folder, point) && len(point) > len(in.Point) {
			in = m
			in.Point = point
		}
	}
	if _, a, ok := smbShare(in); ok {
		return a.URL(), in.Point
	}
	booked := ""
	for point := range book {
		if within(folder, point) && len(point) > len(booked) {
			booked = point
		}
	}
	// Something else mounted where the share was - a disk of the same
	// name - is not the share.
	if booked == "" || len(booked) <= len(in.Point) {
		return "", ""
	}
	if _, a, ok := smbShare(mount{Point: booked, FSType: "smbfs", Source: book[booked]}); ok {
		return a.URL(), booked
	}
	return "", ""
}

// mountOf is the folder the share `want` is open at in `mounts`, or "".
func mountOf(mounts []mount, want netshare.Address) string {
	for _, m := range mounts {
		if _, a, ok := smbShare(m); ok && a.Is(want) {
			return filepath.Clean(m.Point)
		}
	}
	return ""
}

// opening is how the share `a` is opened again: by the server's name and
// the user it was last seen open under, where the book knows them, so
// macOS signs in with the account and the server name the keychain holds
// the password for. The book's line is taken when it names the same
// share on the same server - by its name, or by another name of the same
// server (`sameServer`): tower for tower.home. Measured on the test Mac:
// with no share of the server open, smb://tower/Software brought
// Finder's sign-in up with the Mac's own account name in it, where the
// keychain holds editor's password for tower.home;
// smb://editor@tower.home/Software opened at once.
func opening(book shareBook, a netshare.Address, sameServer func(x, y string) bool) (netshare.Address, string) {
	points := slices.Sorted(maps.Keys(book))
	seen := func(point string) (string, netshare.Address, bool) {
		return smbShare(mount{Point: point, FSType: "smbfs", Source: book[point]})
	}
	for _, point := range points {
		if user, was, ok := seen(point); ok && user != "" && was.Is(a) {
			return a, user
		}
	}
	for _, point := range points {
		user, was, ok := seen(point)
		if ok && user != "" && strings.EqualFold(was.Name, a.Name) && !was.Is(a) && sameServer(a.Server, was.Server) {
			return was, user
		}
	}
	return a, ""
}

// shareURL is the address `open` is handed: smb://[user@]server/share,
// with a name a URL cannot hold as it is escaped.
func shareURL(a netshare.Address, user string) string {
	u := url.URL{Scheme: "smb", Host: a.Server, Path: "/" + a.Name}
	if user != "" {
		u.User = url.User(user)
	}
	return u.String()
}
