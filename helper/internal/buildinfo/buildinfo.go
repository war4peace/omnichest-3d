// Package buildinfo holds what scripts/build-helper.sh stamps into the
// program with -ldflags -X: the version it reports to the server and the
// moment it was built, which install uses to tell an update from a
// downgrade.
package buildinfo

import (
	"runtime"
	"time"
)

var (
	// Version is "<helper/VERSION.<platform>>+<short hash of the last
	// commit to what this platform's build compiles>", e.g.
	// "0.1.1+f339c6b": the helper's own version, not the tool's, and its
	// platform's own.
	Version = "dev"
	// BuildTime is RFC 3339, UTC.
	BuildTime = ""
)

// Time is BuildTime parsed, or the zero time for a development build.
func Time() time.Time {
	t, err := time.Parse(time.RFC3339, BuildTime)
	if err != nil {
		return time.Time{}
	}
	return t
}

// UserAgent is sent with every request: the version, and the platform it
// was built for, which is how the server knows which build to compare it
// with. A helper from before names none, and is a Windows one.
func UserAgent() string {
	return "OmniChest3D-Helper/" + Version + " (" + runtime.GOOS + ")"
}

// Describe is how the program names itself to a person, in its tray
// menu: the version, and the day it was built. The day is there because
// two builds of one version differ only in a git hash, which says
// nothing to somebody checking whether an update took.
func Describe() string {
	built := Time()
	if built.IsZero() {
		return "Version " + Version
	}
	return "Version " + Version + ", built " + built.Format("2 Jan 2006")
}
