package slicers

import (
	"bytes"
	"encoding/xml"
	"strings"

	"omnichest3d/helper/internal/winpath"
)

// Package is one installed Microsoft Store package, as Windows reports
// it.
type Package struct {
	// FullName is the package's full name, e.g.
	// OrcaSlicer.OrcaSlicer_2.4.3.0_x64__3qd7h69xpne0g.
	FullName string
	// Folder is where Windows installed it, under WindowsApps.
	Folder string
	// Manifest is its AppxManifest.xml, or nil if it could not be read.
	Manifest []byte
}

// fullTrust is the entry point of a packaged DESKTOP program. Anything
// else is a sandboxed app, which cannot open a file on the share by its
// path, so it is never offered as a slicer.
const fullTrust = "Windows.FullTrustApplication"

type appxManifest struct {
	Identity struct {
		Version string `xml:"Version,attr"`
	} `xml:"Identity"`
	Applications []struct {
		ID         string `xml:"Id,attr"`
		Executable string `xml:"Executable,attr"`
		EntryPoint string `xml:"EntryPoint,attr"`
	} `xml:"Applications>Application"`
}

// packagedApp is what detection takes from a package: the program the
// recipe knows, the id Windows starts it by, and the package's version.
type packagedApp struct {
	Program string
	AppID   string
	Version string
}

// readPackage finds the recipe's program in a package, or says why it
// is not there. `family` is the package family the recipe named, and
// becomes the first half of the app's id, <family>!<application id> -
// what Windows calls an AppUserModelID, and the only handle a packaged
// app can be started by with a command line.
func readPackage(recipe Recipe, family string, pkg Package) (packagedApp, string) {
	if len(pkg.Manifest) == 0 {
		return packagedApp{}, "its AppxManifest.xml could not be read"
	}
	var m appxManifest
	if err := xml.Unmarshal(bytes.TrimPrefix(pkg.Manifest, []byte("\xef\xbb\xbf")), &m); err != nil {
		return packagedApp{}, "its AppxManifest.xml could not be read: " + err.Error()
	}
	var names []string
	for _, app := range m.Applications {
		names = append(names, app.Executable)
		program, ok := packageProgram(pkg.Folder, app.Executable)
		if !ok || !matchesProgram(recipe, program) {
			continue
		}
		if app.EntryPoint != fullTrust {
			return packagedApp{}, app.Executable + " runs sandboxed (" + app.EntryPoint + "), so it could not open a file from the share"
		}
		if app.ID == "" {
			return packagedApp{}, app.Executable + " has no application id to start it by"
		}
		return packagedApp{Program: program, AppID: family + "!" + app.ID, Version: m.Identity.Version}, ""
	}
	if len(names) == 0 {
		return packagedApp{}, "its manifest lists no programs"
	}
	return packagedApp{}, "its manifest lists " + strings.Join(names, ", ") + ", not " + strings.Join(recipe.Programs, " or ")
}

// packageProgram is the manifest's Executable inside the package folder.
// A signed Store package is not an attacker, but a path that climbs out
// of the folder is still refused rather than trusted: the program the
// helper starts must be one it can see is the package's own.
func packageProgram(folder, executable string) (string, bool) {
	if folder == "" || executable == "" {
		return "", false
	}
	segments := strings.FieldsFunc(executable, func(r rune) bool { return r == '\\' || r == '/' })
	for _, segment := range segments {
		if winpath.CheckSegment(segment) != nil {
			return "", false
		}
	}
	program := winpath.Join(folder, segments...)
	if !winpath.Under(program, folder) {
		return "", false
	}
	return program, true
}
