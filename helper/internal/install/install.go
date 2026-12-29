// Package install decides what running the program means: set it up for
// this user, replace an older copy, or just run
// (architecture.md, "The helper").
//
// The helper is downloaded from the WebUI and run from wherever the
// browser put it. On that first run it installs itself for the current
// user - no administrator rights, no installer - and everything after
// that starts from the installed copy.
package install

import (
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"omnichest3d/helper/internal/winpath"
)

// Build is a version of the helper.
type Build struct {
	Version string    `json:"version"`
	Time    time.Time `json:"build_time"`
}

// Action is what this run should do.
type Action int

const (
	// Run means this is the installed copy: carry on into the tray.
	Run Action = iota
	// Install means copy this program into place and start it there.
	Install
	// Update means the same, over an older copy.
	Update
	// Downgrade means the same, over a newer copy, which needs a second
	// yes from the user.
	Downgrade
	// AlreadyRunning means a copy is already in the notification area.
	AlreadyRunning
	// StartInstalled means the installed copy is this same build, so
	// just start it.
	StartInstalled
)

// Decide works out what to do. `installed` is what the install folder
// holds, or nil when nothing is installed yet.
func Decide(exePath, installedPath string, installed *Build, this Build, running bool) Action {
	if winpath.Equal(exePath, installedPath) {
		if running {
			return AlreadyRunning
		}
		return Run
	}
	switch {
	case installed == nil:
		return Install
	case installed.Version == this.Version || sameBuild(this, *installed):
		if running {
			return AlreadyRunning
		}
		return StartInstalled
	case newer(this, *installed):
		return Update
	default:
		return Downgrade
	}
}

// SetsStartup says whether installing this way turns "Start with
// Windows" on. Only a first install does: an update or a downgrade
// replaces the program in the same place, where the Run value already
// points, and turning it on again would undo a user who had turned it
// off.
func SetsStartup(action Action) bool {
	return action == Install
}

// newer says whether a is a later build than b.
//
// THE VERSION DECIDES, and the build time only settles two builds of
// the SAME version. It used to be the other way round, and `-X
// main.buildTime=$(date …)` makes every build byte-different: an
// installed 0.0.2 built on the 10th, against a 0.0.1 rebuilt on the
// 18th, came out as "Update" - a silent downgrade, since only a real
// Downgrade asks a second time.
//
// Equal versions still fall to the clock, which is what makes "rebuild
// and reinstall" work while a version is being worked on. Newer says
// whether build a is newer than build b, by the rule the installer
// decides with: the tray's "Update available" asks it of the build the
// server offers, as the server does in Python (helper_dist.is_older).
func Newer(a, b Build) bool {
	return newer(a, b)
}

func newer(a, b Build) bool {
	if by := compareVersions(a.Version, b.Version); by != 0 {
		return by > 0
	}
	if !a.Time.IsZero() && !b.Time.IsZero() {
		return a.Time.After(b.Time)
	}
	return false
}

// sameBuild says whether a and b are one build under two names: the same
// version apart from its "+build" part, and the same build time.
// scripts/build-helper.sh stamped the repository's HEAD into the version
// but took the time from the helper's last commit, so an unchanged
// helper built at two HEADs came out as two versions with one time - and
// newer, finding neither time after the other, called each a downgrade
// from the other. The script stamps the helper's own commit now; this
// keeps a copy built the old way from asking the downgrade question
// about itself.
func sameBuild(a, b Build) bool {
	return compareVersions(a.Version, b.Version) == 0 && !a.Time.IsZero() && a.Time.Equal(b.Time)
}

const installedName = "installed.json"

// Installed is what is installed: the record of the last install in
// `dir`, while the program at `program` is there - nil when nothing is
// installed. The record is in AppData and the program in
// AppData\Programs, so deleting the Programs folder by hand left the
// record behind. The same build then decided "start the installed
// copy", which was not there, and said it could not be started - every
// time, with no way to install again short of a newer build. Only
// absence is absence: a program that cannot be looked at keeps its
// record, and starting it says why.
func Installed(dir, program string) *Build {
	if _, err := os.Stat(program); errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	return ReadInstalled(dir)
}

// ReadInstalled reads what was installed last, or nil.
func ReadInstalled(dir string) *Build {
	data, err := os.ReadFile(filepath.Join(dir, installedName))
	if err != nil {
		return nil
	}
	var build Build
	if err := json.Unmarshal(data, &build); err != nil || build.Version == "" {
		return nil
	}
	return &build
}

// WriteInstalled records what has just been installed.
func WriteInstalled(dir string, build Build) error {
	data, err := json.MarshalIndent(build, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(dir, installedName), append(data, '\n'), 0o600)
}

// ForgetInstalled is part of uninstalling.
func ForgetInstalled(dir string) error {
	err := os.Remove(filepath.Join(dir, installedName))
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	return err
}

// CopyProgram puts this program where it belongs.
//
// The bytes are copied rather than the file, on purpose: a file the
// browser downloaded carries a mark that says it came from the
// internet, and copying the file would carry that into the installed
// copy, where it would bring up a warning on every start. If the old
// copy cannot be replaced because it is still running, it is moved
// aside and deleted at the next start.
func CopyProgram(src, dst string) error {
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	if err := writeProgram(src, dst); err == nil {
		return nil
	} else if !busy(err) {
		return err
	}
	aside := dst + ".old"
	_ = os.Remove(aside)
	if err := os.Rename(dst, aside); err != nil {
		return err
	}
	return writeProgram(src, dst)
}

// CleanUpOldCopies removes what an update had to move aside.
func CleanUpOldCopies(dir string) {
	matches, err := filepath.Glob(filepath.Join(dir, "*.old"))
	if err != nil {
		return
	}
	for _, path := range matches {
		_ = os.Remove(path)
	}
}

// MayRemove reports whether -remove-folder is allowed to delete dir.
//
// The uninstall leaves a copy of the helper in the temp folder whose
// only job is to wait for the tray to exit and then delete the install
// folder, and it takes the folder as an argument - so without a check
// the shipped program would carry a hidden recursive-delete switch that
// deletes whatever it is pointed at. It needs the argument (the copy is
// not the installed program and cannot ask where it lives), so the
// answer is to check it: the install folder itself, and nothing else.
//
// Not an escalation - anything that can run the helper with arguments
// can already delete the user's files - but a program in every user's
// Programs folder should not be the easiest way to do it.
func MayRemove(dir, installDir string) bool {
	if dir == "" || installDir == "" {
		return false
	}
	return winpath.Equal(dir, installDir)
}

func writeProgram(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(dst, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o755)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		out.Close()
		return err
	}
	return out.Close()
}

func busy(err error) bool {
	return errors.Is(err, os.ErrPermission) || strings.Contains(strings.ToLower(err.Error()), "being used by another process")
}

// compareVersions orders two versions by what they say about order.
// Everything after "+" is build metadata - here, the commit hash - and
// says nothing about it, which is semver's rule too. The last step used
// to compare the whole strings, hash included, so two builds of one
// version were never equal and the build time that exists to settle
// them was never asked: 0.0.1+7766d6c came out older than
// 0.0.1+a073239, built twenty minutes before it, because "7" sorts
// before "a".
func compareVersions(a, b string) int {
	a, b = withoutBuild(a), withoutBuild(b)
	aParts, bParts := versionParts(a), versionParts(b)
	for i := 0; i < len(aParts) || i < len(bParts); i++ {
		var x, y int
		if i < len(aParts) {
			x = aParts[i]
		}
		if i < len(bParts) {
			y = bParts[i]
		}
		if x != y {
			if x > y {
				return 1
			}
			return -1
		}
	}
	return strings.Compare(a, b)
}

// withoutBuild is a version without its "+build" part.
func withoutBuild(version string) string {
	if i := strings.IndexByte(version, '+'); i >= 0 {
		return version[:i]
	}
	return version
}

func versionParts(version string) []int {
	var out []int
	for _, part := range strings.Split(version, ".") {
		n, err := strconv.Atoi(strings.TrimSpace(part))
		if err != nil {
			break
		}
		out = append(out, n)
	}
	return out
}
