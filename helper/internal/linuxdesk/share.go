package linuxdesk

import (
	"net/url"
	"path/filepath"
	"strings"

	netshare "omnichest3d/helper/internal/share"
)

// Which share a folder is on, read from the folder's own path: a share the
// desktop opened is a folder of the person's runtime folder whose name says
// the server and the share, and it keeps saying so after the share has
// closed, at a logout, which is when the helper needs it.
//
//   - GNOME's Files, through gvfs:
//     <runtime>/gvfs/smb-share:server=tower,share=software/...
//   - Plasma's Dolphin, through kio-fuse, named afresh at each login:
//     <runtime>/kio-fuse-AbCdEf/smb/[user@]tower/Software/...
//
// A kernel mount, an fstab line, says nothing of the kind once it is
// gone, and the helper does not open one: that needs root.

// shareOf is the share `folder` is on, and the folder the share begins
// at, or "" for a folder on no share the desktop opened. `runtime` is
// the person's runtime folder, /run/user/<uid>.
func shareOf(runtime, folder string) (address, root string) {
	if runtime == "" || folder == "" {
		return "", ""
	}
	rel, err := filepath.Rel(filepath.Clean(runtime), filepath.Clean(folder))
	if err != nil || rel == "." || strings.HasPrefix(rel, "..") {
		return "", ""
	}
	parts := strings.Split(rel, string(filepath.Separator))
	switch {
	case len(parts) >= 2 && parts[0] == "gvfs":
		if a, ok := gvfsShare(parts[1]); ok {
			return a.URL(), filepath.Join(runtime, parts[0], parts[1])
		}
	case len(parts) >= 4 && strings.HasPrefix(parts[0], "kio-fuse-") && parts[1] == "smb":
		if a, ok := netshare.Parse("smb://" + parts[2] + "/" + parts[3]); ok {
			return a.URL(), filepath.Join(runtime, parts[0], parts[1], parts[2], parts[3])
		}
	}
	return "", ""
}

// gvfsShare reads one of gvfs's folder names,
// smb-share:server=tower,share=software, with a domain and a user
// sometimes among them, and a character a name cannot hold escaped as
// %XX.
func gvfsShare(name string) (netshare.Address, bool) {
	rest, ok := strings.CutPrefix(name, "smb-share:")
	if !ok {
		return netshare.Address{}, false
	}
	var a netshare.Address
	for _, field := range strings.Split(rest, ",") {
		key, value, found := strings.Cut(field, "=")
		if !found {
			continue
		}
		if unescaped, err := url.PathUnescape(value); err == nil {
			value = unescaped
		}
		switch key {
		case "server":
			a.Server = value
		case "share":
			a.Name = value
		}
	}
	if a.Server == "" || a.Name == "" {
		return netshare.Address{}, false
	}
	return a, true
}

// gvfsFolderFor is the folder of gvfs's mount, among `names`, that holds
// the share `want`, or "".
func gvfsFolderFor(gvfs string, names []string, want netshare.Address) string {
	for _, name := range names {
		if a, ok := gvfsShare(name); ok && a.Is(want) {
			return filepath.Join(gvfs, name)
		}
	}
	return ""
}

// enteredShare is whether `address`, a folder Dolphin went into, is the
// share `want` itself - smb://[user@]tower/Software, case aside - which
// it says once it has signed in, with the user name KIO keeps the
// password under.
func enteredShare(address string, want netshare.Address) bool {
	u, err := url.Parse(address)
	if err != nil || !strings.EqualFold(u.Scheme, "smb") || u.Port() != "" {
		return false
	}
	path := strings.Trim(u.Path, "/")
	if path == "" || strings.Contains(path, "/") {
		return false
	}
	return netshare.Address{Server: u.Hostname(), Name: path}.Is(want)
}
