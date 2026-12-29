package macdesk

import (
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
)

// Reading apps (apps.go): the one file of macdesk, beside those that
// touch only the helper's own files, that opens a file or lists a folder
// (TestTheShareIsNeverRead) - and only in the Applications folders, each
// path checked there after its links are followed, so a link to a share
// or to Downloads is never read through.

// maxInfoPlist is the most of an Info.plist read. The slicers' are 2 to
// 9 KB (measured).
const maxInfoPlist = 1 << 20

// inApplicationsReally is `path` with its links followed, when that is in
// an Applications folder, or the reason it is not read.
func inApplicationsReally(path, home string) (string, error) {
	real, err := filepath.EvalSymlinks(path)
	if err != nil {
		return "", err
	}
	if !inApplications(real, realHome(home)) {
		return "", fmt.Errorf("%s is not in an Applications folder", real)
	}
	return real, nil
}

// realHome is the home folder with its links followed, as a path with
// its links followed is compared with it: a folder under /var is under
// /private/var on a Mac.
func realHome(home string) string {
	if real, err := filepath.EvalSymlinks(home); err == nil {
		return real
	}
	return home
}

// readAppPlist is the Info.plist of the app at `app`, in an Applications
// folder.
func readAppPlist(app, home string) ([]byte, error) {
	if _, err := inApplicationsReally(app, home); err != nil {
		return nil, err
	}
	plist, err := inApplicationsReally(filepath.Join(app, "Contents", "Info.plist"), home)
	if err != nil {
		return nil, err
	}
	file, err := os.Open(plist)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, maxInfoPlist+1))
	if err != nil {
		return nil, err
	}
	if len(data) > maxInfoPlist {
		return nil, fmt.Errorf("it is larger than %d bytes", maxInfoPlist)
	}
	return data, nil
}

// listApplications is the names of the folders, apps among them, in an
// Applications folder or in a folder in one; nothing for any other
// folder. Hidden ones are left out.
func listApplications(dir, home string) []string {
	real, err := filepath.EvalSymlinks(dir)
	if err != nil {
		return nil
	}
	home = realHome(home)
	if !slices.Contains(applicationsFolders(home), real) && !inApplications(real, home) {
		return nil
	}
	items, err := os.ReadDir(real)
	if err != nil {
		return nil
	}
	var names []string
	for _, item := range items {
		if strings.HasPrefix(item.Name(), ".") {
			continue
		}
		if item.IsDir() || item.Type()&fs.ModeSymlink != 0 {
			names = append(names, item.Name())
		}
	}
	return names
}
