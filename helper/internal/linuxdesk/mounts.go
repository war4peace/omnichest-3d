package linuxdesk

import (
	"path/filepath"
	"strconv"
	"strings"
	"unicode"

	"omnichest3d/helper/internal/winpath"
)

// Finding the library on Linux: the shares this computer has open, read from
// the mount table, each tried with the tail of the server's path, as Windows
// tries its mapped drives.

// paths are the rules the opener checks and joins a request's path by
// on Linux (opener.Paths): a name the server sent may hold anything a
// Linux name may, but never a slash, a NUL or a control character, and
// is never empty, `.` or `..`; and a path is under a folder only past a
// slash, compared as it is spelled, since Linux tells R10 from r10.
type paths struct{}

func (paths) CheckSegment(s string) *winpath.Problem {
	switch {
	case s == "":
		return &winpath.Problem{Reason: "an empty path element"}
	case s == "." || s == "..":
		return &winpath.Problem{Reason: "a path element made only of dots"}
	}
	for _, r := range s {
		switch {
		case r == '/':
			return &winpath.Problem{Reason: "a path element containing a slash"}
		case r == 0 || unicode.IsControl(r):
			return &winpath.Problem{Reason: "a path element containing a control character"}
		}
	}
	return nil
}

func (paths) Join(root string, segments ...string) string {
	return filepath.Join(append([]string{root}, segments...)...)
}

func (paths) Under(path, root string) bool {
	path, root = filepath.Clean(path), filepath.Clean(root)
	prefix := root
	if !strings.HasSuffix(prefix, "/") {
		prefix += "/"
	}
	return len(path) > len(prefix) && strings.HasPrefix(path, prefix)
}

func (paths) Dir(path string) string { return filepath.Dir(path) }

// mount is one line of /proc/self/mountinfo, as far as finding a share
// needs it.
type mount struct {
	Point  string
	FSType string
	Source string
}

// network is what the kernel mounts a share as: an fstab line, or a
// `mount -t cifs` by hand.
var network = map[string]bool{"cifs": true, "smb3": true, "nfs": true, "nfs4": true}

// parseMountinfo reads the mount table (proc(5)): the mount point is the
// fifth field, and the filesystem type and source follow the " - " that
// ends the optional fields. A space, a tab, a line break or a backslash
// in a path is written as an octal escape.
func parseMountinfo(text string) []mount {
	var mounts []mount
	for _, line := range strings.Split(text, "\n") {
		fields := strings.Fields(line)
		dash := -1
		for i, field := range fields {
			if field == "-" && i >= 6 {
				dash = i
				break
			}
		}
		if dash < 0 || len(fields) < dash+3 {
			continue
		}
		mounts = append(mounts, mount{
			Point:  unescapeOctal(fields[4]),
			FSType: fields[dash+1],
			Source: unescapeOctal(fields[dash+2]),
		})
	}
	return mounts
}

// unescapeOctal turns the table's \040 back into a space, and the like.
func unescapeOctal(s string) string {
	if !strings.Contains(s, `\`) {
		return s
	}
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		if s[i] == '\\' && i+3 < len(s) {
			if n, err := strconv.ParseUint(s[i+1:i+4], 8, 8); err == nil {
				b.WriteByte(byte(n))
				i += 3
				continue
			}
		}
		b.WriteByte(s[i])
	}
	return b.String()
}

// shareFolders are the folders a share's files begin in, in the order they
// are worth trying: the kernel's network mounts first, since an fstab mount
// outlives a logout and is what a person set up on purpose; then the shares
// Files has open, each a folder of gvfs's mount named
// smb-share:server=…,share=…; then those Dolphin has handed to other
// programs through kio-fuse, <mount>/smb/<user@host>/<share>. `list` names a
// folder's folders; it is asked only of gvfs's and kio-fuse's mounts.
func shareFolders(mounts []mount, list func(string) []string) []string {
	var kernel, files, dolphin []string
	for _, m := range mounts {
		switch {
		case network[m.FSType]:
			kernel = append(kernel, m.Point)
		case m.FSType == "fuse.gvfsd-fuse":
			for _, name := range list(m.Point) {
				if strings.HasPrefix(name, "smb-share:") || strings.HasPrefix(name, "nfs:") {
					files = append(files, filepath.Join(m.Point, name))
				}
			}
		case m.FSType == "fuse.kio-fuse":
			for _, authority := range list(filepath.Join(m.Point, "smb")) {
				for _, share := range list(filepath.Join(m.Point, "smb", authority)) {
					dolphin = append(dolphin, filepath.Join(m.Point, "smb", authority, share))
				}
			}
		}
	}
	return append(append(kernel, files...), dolphin...)
}

// candidates are the folders the library could be at: each share's
// folder with the server's path cut from the left, deepest first, so the
// server's /mnt/nas/shared/3DPrinting/Models is tried as
// <share>/3DPrinting/Models before <share>/Models and the share itself -
// a share being, as on Windows, some folder of the server's own.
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
