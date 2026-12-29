package linuxdesk

import (
	"context"
	"os"
	"path/filepath"
)

// files is the opener's view of the filesystem on Linux (opener.Files)
// and the library search's (library.Env's Exists).
type files struct{}

// FullPath is the path made absolute and clean: `..` and `.` resolved as
// the kernel would, before the opener checks it is under the library.
func (files) FullPath(path string) (string, error) {
	return filepath.Abs(path)
}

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

// IsProgram is a file allowed to run, its symbolic links followed: a
// Snap's command is one to the snap program, and an AppImage saved from
// a browser is not allowed until the person allows it.
func (files) IsProgram(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.Mode().IsRegular() && info.Mode().Perm()&0o111 != 0
}

// ANSISafe is always true: a Linux program is handed its arguments as
// they are, with no code page between, unlike Windows'.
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

// Secrets keeps the key as it is (config.Secrets): Linux has no DPAPI, and
// a file only this user can read is better than the desktop's keyring,
// which on an automatic login asks for a new password the first time.
// config.Open makes the folder 0700 and the key file 0600.
type Secrets struct{}

func (Secrets) Protect(plain []byte) ([]byte, error)    { return plain, nil }
func (Secrets) Unprotect(sealed []byte) ([]byte, error) { return sealed, nil }
