package macdesk

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
)

// Installing the app: the whole .app folder copied into the person's own
// Applications folder, with Go's own file functions. They copy no
// extended attributes, so the copy carries no mark of Safari's download,
// and macOS starts it with no question (measured).

// copyTree copies the folder `src` to `dst`, which must not exist yet:
// folders, files with their permission bits, and symbolic links as
// links. Nothing else - no device, no socket - is in an app.
func copyTree(src, dst string) error {
	return filepath.WalkDir(src, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		info, err := entry.Info()
		if err != nil {
			return err
		}
		switch mode := info.Mode(); {
		case mode.IsDir():
			return os.Mkdir(target, mode.Perm()|0o700)
		case mode&fs.ModeSymlink != 0:
			link, err := os.Readlink(path)
			if err != nil {
				return err
			}
			return os.Symlink(link, target)
		case mode.IsRegular():
			return copyFile(path, target, mode.Perm())
		default:
			return fmt.Errorf("%s is neither a file, a folder nor a link", path)
		}
	})
}

func copyFile(src, dst string, perm fs.FileMode) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(dst, os.O_WRONLY|os.O_CREATE|os.O_EXCL, perm)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		out.Close()
		return err
	}
	return out.Close()
}

// replaceApp puts a copy of the app at `src` at `dst`: copied beside it
// first under a hidden name, then the old one renamed aside, the new one
// renamed into its place and the old one removed. A copy that fails
// leaves the installed app as it was; a running copy of the old one goes
// on running from files the system still holds.
func replaceApp(src, dst string) error {
	if !strings.HasSuffix(dst, ".app") || !filepath.IsAbs(dst) {
		return fmt.Errorf("%s is not an app's place", dst)
	}
	dir := filepath.Dir(dst)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	fresh, err := os.MkdirTemp(dir, "."+filepath.Base(dst)+".new-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(fresh)
	staged := filepath.Join(fresh, filepath.Base(dst))
	if err := copyTree(src, staged); err != nil {
		return err
	}

	var old string
	if _, err := os.Lstat(dst); err == nil {
		old = filepath.Join(fresh, "old-"+filepath.Base(dst))
		if err := os.Rename(dst, old); err != nil {
			return err
		}
	} else if !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	if err := os.Rename(staged, dst); err != nil {
		if old != "" {
			_ = os.Rename(old, dst)
		}
		return err
	}
	return nil
}

// removeApp removes the app at `dst`, only ever one named as the helper's.
func removeApp(dst string) error {
	if filepath.Base(dst) != BundleName || !filepath.IsAbs(dst) {
		return fmt.Errorf("%s is not the helper's app", dst)
	}
	return os.RemoveAll(dst)
}
