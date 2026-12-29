//go:build darwin

package macdesk

import (
	"bytes"
	"context"
	"log/slog"
	"os"
	"os/exec"
	"strings"
	"time"

	"omnichest3d/helper/internal/slicers"
)

const (
	// spotlightProgram and plistProgram are macOS's own, by their full
	// paths, so nothing on the PATH can stand in for them.
	spotlightProgram = "/usr/bin/mdfind"
	plistProgram     = "/usr/bin/plutil"
	// spotlightWait is what one question to Spotlight may take: all five
	// slicers' took about 15 ms on the test Mac.
	spotlightWait = 5 * time.Second
)

// FindSlicers looks for the slicers on this Mac (appFinder): by Spotlight
// and in the Applications folders, each app's Info.plist read for its
// identifier and version.
func (d *Desktop) FindSlicers() ([]slicers.Found, []slicers.Skipped) {
	home, err := os.UserHomeDir()
	if err != nil {
		home = ""
	}
	return appFinder{
		home:      home,
		spotlight: spotlight,
		list:      func(dir string) []string { return listApplications(dir, home) },
		info:      func(app string) ([]byte, error) { return readAppPlist(app, home) },
		toXML:     plistAsXML,
		isProgram: files{}.IsProgram,
	}.find()
}

// spotlight is every app Spotlight knows by the identifier `id`, one a
// line. A Mac whose Spotlight is off, or not done indexing, answers
// nothing, and the Applications folders are looked through all the same.
func spotlight(id string) []string {
	if strings.ContainsAny(id, `"\`) {
		return nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), spotlightWait)
	defer cancel()
	out, err := exec.CommandContext(ctx, spotlightProgram, `kMDItemCFBundleIdentifier == "`+id+`"`).Output()
	if err != nil {
		slog.Warn("Spotlight did not answer", "app", id, "error", err)
		return nil
	}
	var paths []string
	for _, line := range strings.Split(string(out), "\n") {
		if line = strings.TrimSpace(line); line != "" {
			paths = append(paths, line)
		}
	}
	return paths
}

// plistAsXML turns a binary property list into XML through macOS's
// plutil, the list handed to it, so it opens no file itself.
func plistAsXML(data []byte) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), spotlightWait)
	defer cancel()
	cmd := exec.CommandContext(ctx, plistProgram, "-convert", "xml1", "-o", "-", "-")
	cmd.Stdin = bytes.NewReader(data)
	return cmd.Output()
}
