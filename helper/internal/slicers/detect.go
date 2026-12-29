package slicers

import (
	"fmt"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"omnichest3d/helper/internal/winpath"
)

// UninstallEntry is one "Programs and Features" entry, as read from the
// registry. Every field may be missing: a measured inventory has an
// entry with no version, one whose icon is a .ico, and one that points
// at a program that was replaced by a newer version.
type UninstallEntry struct {
	Key             string
	DisplayName     string
	DisplayVersion  string
	Publisher       string
	InstallLocation string
	DisplayIcon     string
	UninstallString string
}

// Source is everything detection needs from Windows.
type Source interface {
	UninstallEntries() []UninstallEntry
	// SchemeCommand is HKCR\<scheme>\shell\open\command, or "".
	SchemeCommand(scheme string) string
	// AppPath is the App Paths entry for a program name, or "".
	AppPath(program string) string
	// VendorInstallDir is an install folder a vendor recorded, or "".
	VendorInstallDir(key string) string
	FileExists(path string) bool
	// FileVersion is the program's own version resource, or "".
	FileVersion(path string) string
	// CanonicalPath is the path as Windows spells it on disk. The
	// PrusaSlicer family hashes this to find a running window, so the
	// spelling has to match what the Start menu uses.
	CanonicalPath(path string) string
	// Packages are the installed Microsoft Store packages of one package
	// family, for the current user.
	Packages(family string) []Package
}

// Found is one installed slicer.
type Found struct {
	RecipeID string
	Name     string
	Version  string
	Program  string
	// AppID is set for a Microsoft Store install, which cannot be started
	// by running Program: Windows starts it by this id instead. On Linux
	// it is a Flatpak's id, or a Snap's name (Sandbox).
	AppID string
	// Form is how a Linux slicer was installed, in the words the tray
	// uses: "Flathub", "Snap", "AppImage", "Ubuntu package". Windows names
	// none.
	Form string
	// Sandbox is how a Linux slicer that runs in a sandbox is started
	// (SandboxFlatpak, SandboxSnap); empty for a program run as itself.
	Sandbox string
	From    string // where it was found, for the log
}

// The sandboxes a Linux slicer may run in, each started its own way
// (opener.Launcher.StartSandboxed).
const (
	SandboxFlatpak = "flatpak"
	SandboxSnap    = "snap"
)

// InstallLabel tells one installation from another of the same slicer,
// in the tray's "Use …": its version, and on Linux its form.
func (f Found) InstallLabel() string {
	switch {
	case f.Form == "":
		return f.Version
	case f.Version == "":
		return f.Form
	}
	return f.Version + ", " + f.Form
}

// Skipped is something that looked like a slicer and was passed over,
// with the reason - written to the helper's log on every scan, so a
// slicer that does not appear explains itself. Only things that already
// resembled the slicer are recorded: an entry with its name, its
// package family, its link handler or App Paths entry. Every other
// program on the computer is nobody's business.
type Skipped struct {
	Recipe string
	Where  string
	Why    string
}

var versionInText = regexp.MustCompile(`\d+(\.\d+)+`)

// Detect returns every installation it can find, newest first within
// each recipe, and what it passed over and why.
func Detect(src Source) ([]Found, []Skipped) {
	var found []Found
	var skipped []Skipped
	for _, recipe := range Recipes {
		f, s := detectRecipe(src, recipe)
		found = append(found, f...)
		skipped = append(skipped, s...)
	}
	return found, skipped
}

func detectRecipe(src Source, recipe Recipe) ([]Found, []Skipped) {
	byPath := map[string]Found{}
	var skipped []Skipped
	skip := func(where, why string) {
		skipped = append(skipped, Skipped{Recipe: recipe.Name, Where: where, Why: why})
	}
	// add keeps a program if it is really there, and says why if not. A
	// duplicate of one already kept counts as kept.
	add := func(program, version, from, appID string) string {
		if program == "" {
			return "it names no program"
		}
		if !matchesProgram(recipe, program) {
			return program + " is not " + strings.Join(recipe.Programs, " or ")
		}
		if !src.FileExists(program) {
			return program + " does not exist"
		}
		program = src.CanonicalPath(program)
		key := strings.ToLower(program)
		if version == "" {
			version = src.FileVersion(program)
		}
		existing, seen := byPath[key]
		// The same program can be named by a stale entry and a current one
		// (Lychee 6.0.2 beside 7.6.6, both pointing at the same file). The
		// higher version is the truth.
		if seen && compareVersions(existing.Version, version) >= 0 {
			return ""
		}
		byPath[key] = Found{
			RecipeID: recipe.ID, Name: recipe.Name, Version: version,
			Program: program, AppID: appID, From: from,
		}
		return ""
	}

	for _, entry := range src.UninstallEntries() {
		name := strings.TrimSpace(entry.DisplayName)
		if !recipe.Match.MatchString(name) {
			continue
		}
		if recipe.Exclude != nil && recipe.Exclude.MatchString(name) {
			continue
		}
		version := firstVersion(entry.DisplayVersion, versionInText.FindString(name), versionInText.FindString(entry.InstallLocation))
		where := "uninstall entry " + entry.Key + " (" + name + ")"
		candidates := programCandidates(recipe, entry)
		var reasons []string
		kept := false
		for _, candidate := range candidates {
			if why := add(candidate, version, "uninstall entry "+entry.Key, ""); why == "" {
				kept = true
			} else {
				reasons = append(reasons, why)
			}
		}
		switch {
		case kept:
		case len(candidates) == 0:
			skip(where, "it records no folder or program to look in")
		default:
			skip(where, firstFew(reasons, 3))
		}
	}
	for _, key := range recipe.VendorKeys {
		if dir := src.VendorInstallDir(key); dir != "" {
			for _, program := range recipe.Programs {
				if why := add(winpath.Join(dir, program), "", `HKLM\Software\`+key, ""); why != "" {
					skip(`HKLM\Software\`+key, why)
				}
			}
		}
	}
	for _, scheme := range recipe.Schemes {
		if command := src.SchemeCommand(scheme); command != "" {
			if why := add(programFromCommand(command), "", scheme+":// handler", ""); why != "" {
				skip("the "+scheme+":// handler", why)
			}
		}
	}
	for _, program := range recipe.Programs {
		if path := src.AppPath(program); path != "" {
			if why := add(winpath.Unquote(path), "", "App Paths", ""); why != "" {
				skip("App Paths "+program, why)
			}
		}
	}
	for _, family := range recipe.Packages {
		for _, pkg := range src.Packages(family) {
			where := "Store package " + pkg.FullName
			app, why := readPackage(recipe, family, pkg)
			if why == "" {
				why = add(app.Program, app.Version, where, app.AppID)
			}
			if why != "" {
				skip(where, why)
			}
		}
	}

	out := make([]Found, 0, len(byPath))
	for _, f := range byPath {
		if recipe.MinMajor > 0 && major(f.Version) < recipe.MinMajor {
			skip(f.From, fmt.Sprintf("version %s is older than %d, a different program under the same name", f.Version, recipe.MinMajor))
			continue
		}
		out = append(out, f)
	}
	sort.Slice(out, func(i, j int) bool {
		if cmp := compareVersions(out[i].Version, out[j].Version); cmp != 0 {
			return cmp > 0
		}
		return out[i].Program < out[j].Program
	})
	return out, skipped
}

// firstFew joins up to n reasons, saying how many more there were.
func firstFew(reasons []string, n int) string {
	if len(reasons) <= n {
		return strings.Join(reasons, "; ")
	}
	return strings.Join(reasons[:n], "; ") + fmt.Sprintf("; and %d more", len(reasons)-n)
}

// programCandidates lists the places an entry may name its program, in
// the order they are trusted.
func programCandidates(recipe Recipe, entry UninstallEntry) []string {
	var out []string
	icon := cleanIcon(entry.DisplayIcon)
	if icon != "" {
		if matchesProgram(recipe, icon) {
			out = append(out, icon)
		}
		// CPack's NSIS template writes "$INSTDIR\" in front of a name
		// that already holds "$INSTDIR\x.exe", which produces a path
		// with a second drive letter inside it.
		if repaired := repairDoubled(icon); repaired != "" && matchesProgram(recipe, repaired) {
			out = append(out, repaired)
		}
		// An icon that is not the program still names its folder, which
		// is how Lychee's logo.ico leads to LycheeSlicer.exe. Whether it
		// is a file or a folder is decided by its extension, not by a
		// dot: "Creality Print 7.2" is a folder with a dot in its name.
		if isFileName(icon) {
			out = append(out, joinAll(winpath.Dir(icon), recipe.Programs)...)
		}
		out = append(out, joinAll(icon, recipe.Programs)...)
	}
	out = append(out, joinAll(strings.TrimSpace(entry.InstallLocation), recipe.Programs)...)
	if program := programFromCommand(entry.UninstallString); program != "" {
		out = append(out, joinAll(winpath.Dir(program), recipe.Programs)...)
	}
	return out
}

func joinAll(folder string, programs []string) []string {
	folder = winpath.Unquote(strings.TrimSpace(folder))
	if folder == "" {
		return nil
	}
	out := make([]string, 0, len(programs))
	for _, program := range programs {
		out = append(out, winpath.Join(folder, program))
	}
	return out
}

// cleanIcon strips the quotes and the ",0" index a DisplayIcon may carry.
func cleanIcon(icon string) string {
	icon = winpath.Unquote(strings.TrimSpace(icon))
	if i := strings.LastIndexByte(icon, ','); i > 2 {
		if _, err := strconv.Atoi(strings.TrimSpace(icon[i+1:])); err == nil {
			icon = strings.TrimSpace(icon[:i])
		}
	}
	return winpath.Unquote(icon)
}

// repairDoubled returns the tail of a path that has a second absolute
// path inside it, or "".
func repairDoubled(path string) string {
	for i := 1; i+2 < len(path); i++ {
		if path[i+1] == ':' && path[i+2] == '\\' && isLetter(path[i]) {
			return path[i:]
		}
	}
	return ""
}

// isFileName reports whether a DisplayIcon names a file rather than the
// folder it sits in.
func isFileName(path string) bool {
	switch winpath.Ext(path) {
	case "exe", "ico", "dll", "icl", "cpl":
		return true
	}
	return false
}

func isLetter(b byte) bool {
	return ('a' <= b && b <= 'z') || ('A' <= b && b <= 'Z')
}

// programFromCommand takes the program out of a registry command line
// such as `"C:\…\x.exe" "--single-instance" "%1"`.
func programFromCommand(command string) string {
	command = strings.TrimSpace(command)
	if command == "" {
		return ""
	}
	if command[0] == '"' {
		if end := strings.IndexByte(command[1:], '"'); end >= 0 {
			return command[1 : end+1]
		}
		return ""
	}
	if i := strings.Index(strings.ToLower(command), ".exe"); i >= 0 {
		return command[:i+4]
	}
	if i := strings.IndexByte(command, ' '); i >= 0 {
		return command[:i]
	}
	return command
}

func matchesProgram(recipe Recipe, path string) bool {
	base := strings.ToLower(winpath.Base(path))
	for _, program := range recipe.Programs {
		if base == strings.ToLower(program) {
			return true
		}
	}
	return false
}

func firstVersion(values ...string) string {
	for _, v := range values {
		if v = strings.TrimSpace(v); v != "" {
			if m := versionInText.FindString(v); m != "" {
				return m
			}
		}
	}
	return ""
}

func major(version string) int {
	n, _ := strconv.Atoi(strings.SplitN(version, ".", 2)[0])
	return n
}

// compareVersions compares dotted numbers, missing parts counting as 0.
func compareVersions(a, b string) int {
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
	return 0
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
