package macdesk

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"unicode"

	"omnichest3d/helper/internal/winpath"
)

// The Mac's path rules and its view of the filesystem: Linux's, as
// linuxdesk has them, since a Mac's paths are written the same way, with
// every path spelled the way a Mac's SMB client lists names before it is
// joined or compared (decompose). Copied rather than shared: the Mac's
// spell every name its own way and take an app for a program, so all one
// copy would share is the segment check and two calls to stat.

// paths are the rules the paths a request names are checked and joined
// by (opener.Paths).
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

// Join spells each part as a Mac lists it: the server sends a name as it
// stores it, and a Mac finds an accented one only by its own spelling.
func (paths) Join(root string, segments ...string) string {
	parts := make([]string, 0, len(segments)+1)
	parts = append(parts, decompose(root))
	for _, segment := range segments {
		parts = append(parts, decompose(segment))
	}
	return filepath.Join(parts...)
}

// Under compares both paths as a Mac spells them, so a folder picked in
// Finder, spelled the Mac's way, holds what Join made under it.
func (paths) Under(path, root string) bool {
	path, root = filepath.Clean(decompose(path)), filepath.Clean(decompose(root))
	prefix := root
	if !strings.HasSuffix(prefix, "/") {
		prefix += "/"
	}
	return len(path) > len(prefix) && strings.HasPrefix(path, prefix)
}

func (paths) Dir(path string) string { return filepath.Dir(path) }

// files is the opener's view of the filesystem (opener.Files) and the
// library search's. Each only asks whether a path is there and what it
// is, which never brings macOS's question about network volumes up;
// opening a file or listing a folder on a share does.
type files struct{}

// FullPath is the path made absolute and clean.
func (files) FullPath(path string) (string, error) { return filepath.Abs(path) }

func (files) IsRegularFile(path string) (bool, error) {
	info, err := os.Stat(path)
	if err != nil {
		return false, err
	}
	return info.Mode().IsRegular(), nil
}

func (files) IsDirectory(path string) (bool, error) {
	info, err := os.Stat(path)
	if err != nil {
		return false, err
	}
	return info.IsDir(), nil
}

// IsProgram is an app - a folder named .app with a program inside it -
// or a file allowed to run.
func (files) IsProgram(path string) bool {
	info, err := os.Stat(path)
	if err != nil {
		return false
	}
	if info.IsDir() {
		if !strings.HasSuffix(strings.ToLower(path), ".app") {
			return false
		}
		plist, err := os.Stat(filepath.Join(path, "Contents", "Info.plist"))
		return err == nil && plist.Mode().IsRegular()
	}
	return info.Mode().IsRegular() && info.Mode().Perm()&0o111 != 0
}

// ANSISafe is always true: a Mac program is handed its arguments as they
// are.
func (files) ANSISafe(path string) bool { return true }

// Exists is whether a file or a folder is there, and gives up when the
// context does: a share that is mounted but unreachable can hold a stat
// for as long as the mount's own timeout.
func (files) Exists(ctx context.Context, path string) bool {
	answer := make(chan bool, 1)
	go func() {
		_, err := os.Stat(path)
		answer <- err == nil
	}()
	select {
	case ok := <-answer:
		return ok
	case <-ctx.Done():
		return false
	}
}

// Secrets keeps the key as it is (config.Secrets), in a file only this user
// can read, as on Linux: config.Open makes the folder 0700 and the key file
// 0600. No keychain, which knows an app signed the basic way by its exact
// build, as macOS's network-volume question does.
type Secrets struct{}

func (Secrets) Protect(plain []byte) ([]byte, error)    { return plain, nil }
func (Secrets) Unprotect(sealed []byte) ([]byte, error) { return sealed, nil }
