package macdesk

import (
	"archive/zip"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
)

// The update the helper fetched itself: the zip the Computers page serves, checked
// against the size and SHA-256 the server offered (protocol.FetchHelper),
// unpacked by the helper into its own settings folder. Go writes no download
// mark, so the copy unpacked starts with no question of macOS's, as the
// installed one does.

// updateFolder is where a fetched update is unpacked and started from,
// in the settings folder: only this person can write there.
const updateFolder = "update"

// maxUnpacked is far more than the app is (9 MB) and far less than a
// disk: what a zip's sizes may add up to.
var maxUnpacked uint64 = 256 << 20

// UpdateDir is where a fetched update is unpacked.
func UpdateDir() string { return filepath.Join(DataDir(), updateFolder) }

// IsFetchedUpdate is whether the program at `program` is the helper's
// app as the helper unpacked a fetched update: the copy whose own
// question the running helper has already asked.
func IsFetchedUpdate(program string) bool {
	return isFetchedIn(UpdateDir(), program)
}

func isFetchedIn(dir, program string) bool {
	return filepath.Clean(program) == ProgramIn(filepath.Join(dir, BundleName))
}

// ForgetFetchedUpdate removes what a fetched update left once it is
// installed, or one that was never started.
func ForgetFetchedUpdate() error { return os.RemoveAll(UpdateDir()) }

// unpackApp unpacks the helper's app from the zip at `archive` into
// `dir`, emptied first, and returns the app's folder,
// dir/OmniChest 3D Helper.app. The zip holds that one folder, as the
// build makes it: every entry is a folder or a file inside it, never a
// link, never a name that leaves it, and the app's program must be in
// it. Anything else is refused, and nothing is started.
func unpackApp(archive, dir string) (string, error) {
	r, err := zip.OpenReader(archive)
	if err != nil {
		return "", fmt.Errorf("the update is not a zip: %w", err)
	}
	defer r.Close()
	if err := os.RemoveAll(dir); err != nil {
		return "", err
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", err
	}
	var total uint64
	for _, entry := range r.File {
		name := strings.TrimSuffix(entry.Name, "/")
		if !fs.ValidPath(name) || (name != BundleName && !strings.HasPrefix(name, BundleName+"/")) {
			return "", fmt.Errorf("the update holds %q, which is not inside %s", entry.Name, BundleName)
		}
		target := filepath.Join(dir, filepath.FromSlash(name))
		switch mode := entry.Mode(); {
		case mode.IsDir():
			if err := os.MkdirAll(target, 0o755); err != nil {
				return "", err
			}
		case mode.IsRegular():
			total += entry.UncompressedSize64
			if total > maxUnpacked {
				return "", fmt.Errorf("the update unpacks to more than %d MB", maxUnpacked>>20)
			}
			if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
				return "", err
			}
			if err := unpackFile(entry, target, mode.Perm()&0o755|0o600); err != nil {
				return "", err
			}
		default:
			return "", fmt.Errorf("the update holds %q, which is neither a file nor a folder", entry.Name)
		}
	}
	app := filepath.Join(dir, BundleName)
	program, err := os.Stat(ProgramIn(app))
	if err != nil || !program.Mode().IsRegular() || program.Mode().Perm()&0o100 == 0 {
		return "", fmt.Errorf("the update holds no %s program", AppName)
	}
	return app, nil
}

// unpackFile writes one file of the zip, exactly its stated size.
func unpackFile(entry *zip.File, target string, perm fs.FileMode) error {
	in, err := entry.Open()
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(target, os.O_WRONLY|os.O_CREATE|os.O_EXCL, perm)
	if err != nil {
		return err
	}
	written, err := io.Copy(out, io.LimitReader(in, int64(entry.UncompressedSize64)+1))
	if closed := out.Close(); err == nil {
		err = closed
	}
	if err == nil && uint64(written) != entry.UncompressedSize64 {
		err = errors.New("the zip says another size")
	}
	if err != nil {
		return fmt.Errorf("%s could not be unpacked: %w", entry.Name, err)
	}
	return nil
}
