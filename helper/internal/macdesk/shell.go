package macdesk

import (
	"fmt"
	"net/url"
	"path/filepath"
	"strings"
)

// isApp is a path macOS would start as an app when asked to open it:
// a folder named .app, in any case.
func isApp(path string) bool {
	return strings.HasSuffix(strings.ToLower(strings.TrimRight(path, "/")), ".app")
}

// appName is an app's name without .app, or a program file's name.
func appName(program string) string {
	name := filepath.Base(program)
	if isApp(name) {
		name = name[:len(name)-len(".app")]
	}
	return name
}

// startedAsApp is how a slicer found as an app is started
// (slicers.Slicer.Sandbox, the seam a Linux Flatpak is started through):
// by macOS, with the files alone (appArgs).
const startedAsApp = "app"

// startedWithFiles is how a slicer is started whose app ignores the files
// that macOS hands over (slicers.Recipe.MacArgs): with the files on its
// command line (commandArgs).
const startedWithFiles = "app, with the files as its arguments"

// openArgs are `open`'s arguments for a slicer found as an app, by the way
// that it is started.
func openArgs(sandbox, app string, files []string) ([]string, error) {
	switch sandbox {
	case startedAsApp:
		return appArgs(app, files)
	case startedWithFiles:
		return commandArgs(app, files)
	}
	return nil, fmt.Errorf("%s is started a way this helper does not know", app)
}

// commandArgs start the app at `app` with `files` as its own arguments. `-n`
// starts a second copy where one runs: without it, `open` only brings that
// one to the front, and the files are lost.
func commandArgs(app string, files []string) ([]string, error) {
	args, err := appArgs(app, files)
	if err != nil {
		return nil, err
	}
	return append([]string{"-n", "-a", app, "--args"}, args[2:]...), nil
}

// appArgs are `open`'s arguments for handing `files` to the app at
// `app`: the app, then the files and nothing else. macOS gives them to
// the copy already running, its window in front, so Windows'
// --single-instance has no place here, and `open` would refuse it. Each
// file is a full path, so none can be read as one of `open`'s options.
func appArgs(app string, files []string) ([]string, error) {
	if !isApp(app) {
		return nil, fmt.Errorf("%s is not an app", app)
	}
	args := []string{"-a", app}
	for _, file := range files {
		if !filepath.IsAbs(file) {
			return nil, fmt.Errorf("%q is not a full path", file)
		}
		args = append(args, file)
	}
	return args, nil
}

// openableURL is the rule OpenURL keeps, as on Windows and Linux: http
// and https only, and only something that parses as an address.
func openableURL(raw string) bool {
	parsed, err := url.Parse(raw)
	return err == nil && (parsed.Scheme == "http" || parsed.Scheme == "https") && parsed.Host != ""
}
