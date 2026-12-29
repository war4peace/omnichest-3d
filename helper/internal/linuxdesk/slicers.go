package linuxdesk

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"omnichest3d/helper/internal/slicers"
)

// Finding the slicers on a Linux desktop. Each way of installing one says
// so in its own place, and a desktop entry is the one place they share:
//
//   - a distribution's package puts one in /usr/share/applications;
//   - a Flatpak exports one, which names it in X-Flatpak;
//   - a Snap does, naming it in X-SnapInstanceName;
//   - an AppImage has none, until somebody makes one, and is found where
//     people keep them.
//
// Which entry is which slicer is the recipes' to say
// (slicers.RecipeForEntry); this file reads the desktop.

// appImageFolders are where people keep AppImages: the two folders
// AppImage tools use, the user's own programs, and where a browser saves
// one.
func appImageFolders(home string) []string {
	return []string{
		filepath.Join(home, "Applications"),
		filepath.Join(home, "AppImages"),
		filepath.Join(home, ".local", "bin"),
		filepath.Join(home, "Downloads"),
	}
}

// entryFolders are the folders desktop entries live in, in the order the
// spec reads them, the first entry of a name winning: the user's own
// data folder, then XDG_DATA_DIRS (or its default), then the folders
// Flatpak and Snap export theirs to, for a helper started where
// XDG_DATA_DIRS does not name them - from a terminal, say.
func entryFolders(home, dataHome, dataDirs string) []string {
	var parents []string
	parents = append(parents, dataHome)
	if dataDirs == "" {
		dataDirs = "/usr/local/share:/usr/share"
	}
	for _, dir := range strings.Split(dataDirs, ":") {
		if filepath.IsAbs(dir) {
			parents = append(parents, dir)
		}
	}
	parents = append(parents,
		filepath.Join(home, ".local", "share", "flatpak", "exports", "share"),
		"/var/lib/flatpak/exports/share",
		"/var/lib/snapd/desktop",
	)
	var out []string
	seen := map[string]bool{}
	for _, parent := range parents {
		dir := filepath.Join(filepath.Clean(parent), "applications")
		if !seen[dir] {
			seen[dir] = true
			out = append(out, dir)
		}
	}
	return out
}

// desktopEntry is one entry file's [Desktop Entry] group, its keys as
// they are written without a locale.
type desktopEntry struct {
	Path string
	Keys map[string]string
}

// parseEntry reads an entry's text. A value's escapes (\s, \n, \t, \r,
// \\) are undone; a key with a locale, Name[de], is not kept.
func parseEntry(path, text string) desktopEntry {
	entry := desktopEntry{Path: path, Keys: map[string]string{}}
	group := ""
	for _, line := range strings.Split(text, "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		if strings.HasPrefix(line, "[") && strings.HasSuffix(line, "]") {
			group = line
			continue
		}
		if group != "[Desktop Entry]" {
			continue
		}
		key, value, ok := strings.Cut(line, "=")
		key = strings.TrimSpace(key)
		if !ok || strings.Contains(key, "[") {
			continue
		}
		if _, seen := entry.Keys[key]; !seen {
			entry.Keys[key] = unescapeValue(strings.TrimSpace(value))
		}
	}
	return entry
}

func unescapeValue(s string) string {
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		if s[i] != '\\' || i+1 == len(s) {
			b.WriteByte(s[i])
			continue
		}
		i++
		switch s[i] {
		case 's':
			b.WriteByte(' ')
		case 'n':
			b.WriteByte('\n')
		case 't':
			b.WriteByte('\t')
		case 'r':
			b.WriteByte('\r')
		default:
			b.WriteByte(s[i])
		}
	}
	return b.String()
}

var errBadExec = errors.New("its Exec line could not be read")

// execArgs splits an Exec value - escapes already undone - into its
// arguments, the spec's way: separated by spaces, an argument in double
// quotes taking `\"`, "\`", `\$` and `\\` as one character, and a field
// code (%f, %F, %u, %U and the rest) standing alone dropped, with `%%`
// a percent sign.
func execArgs(exec string) ([]string, error) {
	var args []string
	var current strings.Builder
	inArg, quoted := false, false
	for i := 0; i < len(exec); i++ {
		c := exec[i]
		switch {
		case quoted && c == '\\' && i+1 < len(exec) && strings.IndexByte("\"`$\\", exec[i+1]) >= 0:
			i++
			current.WriteByte(exec[i])
		case c == '"':
			quoted = !quoted
			inArg = true
		case !quoted && (c == ' ' || c == '\t'):
			if inArg {
				args = append(args, current.String())
				current.Reset()
				inArg = false
			}
		default:
			current.WriteByte(c)
			inArg = true
		}
	}
	if quoted {
		return nil, errBadExec
	}
	if inArg {
		args = append(args, current.String())
	}
	out := args[:0]
	for _, arg := range args {
		if len(arg) == 2 && arg[0] == '%' && arg[1] != '%' {
			continue
		}
		out = append(out, strings.ReplaceAll(arg, "%%", "%"))
	}
	if len(out) == 0 {
		return nil, errBadExec
	}
	return out, nil
}

// finder is what finding the slicers needs from the desktop, so it can be
// tried against a desktop made up for a test.
type finder struct {
	home         string
	entryFolders []string
	appImages    []string
	// distribution is what /etc/os-release calls this system ("Ubuntu"),
	// naming its packages.
	distribution string
	lookPath     func(name string) (string, error)
	isProgram    func(path string) bool
	exists       func(path string) bool
	// run is a program's output, for flatpak, snap and the package
	// manager's queries.
	run func(name string, args ...string) (string, error)

	flatpaks map[string][]flatpakApp
	snaps    map[string]string
}

type flatpakApp struct {
	ID, Version, Installation, Origin string
}

// find is every slicer the desktop has, and what looked like one and was
// passed over.
func (f *finder) find() ([]slicers.Found, []slicers.Skipped) {
	var found []slicers.Found
	var skipped []slicers.Skipped
	seen := map[string]bool{}
	for _, dir := range f.entryFolders {
		for _, path := range entryFiles(dir) {
			id := entryID(dir, path)
			if seen[id] {
				continue
			}
			seen[id] = true
			text, err := os.ReadFile(path)
			if err != nil {
				continue
			}
			entry := parseEntry(path, string(text))
			if entry.Keys["Type"] != "Application" {
				continue
			}
			recipe, ok := slicers.RecipeForEntry(entry.Keys["Name"])
			if !ok {
				continue
			}
			install, why := f.fromEntry(recipe, entry)
			if why != "" {
				skipped = append(skipped, slicers.Skipped{Recipe: recipe.Name, Where: "desktop entry " + path, Why: why})
				continue
			}
			found = append(found, install)
		}
	}
	for _, dir := range f.appImages {
		items, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		for _, item := range items {
			recipe, ok := slicers.RecipeForAppImage(item.Name())
			if !ok {
				continue
			}
			path := filepath.Join(dir, item.Name())
			if !f.isProgram(path) {
				skipped = append(skipped, slicers.Skipped{Recipe: recipe.Name, Where: path,
					Why: "it is not allowed to run as a program: allow it in its Properties"})
				continue
			}
			found = append(found, slicers.Found{
				RecipeID: recipe.ID, Name: recipe.Name, Version: recipe.Linux.AppImageVersion(item.Name()),
				Program: path, Form: "AppImage", From: dir,
			})
		}
	}
	gathered, older := slicers.Gather(found)
	return gathered, append(skipped, older...)
}

// entryFiles are the .desktop files under an applications folder, its
// subfolders included, as the spec has it.
func entryFiles(dir string) []string {
	var out []string
	_ = filepath.WalkDir(dir, func(path string, item fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if item.IsDir() && strings.Count(strings.TrimPrefix(path, dir), "/") > 3 {
			return filepath.SkipDir
		}
		if !item.IsDir() && strings.HasSuffix(item.Name(), ".desktop") {
			out = append(out, path)
		}
		return nil
	})
	return out
}

// entryID is the spec's desktop file ID: the path under the applications
// folder, with each / a -.
func entryID(dir, path string) string {
	rel, err := filepath.Rel(dir, path)
	if err != nil {
		return path
	}
	return strings.ReplaceAll(rel, "/", "-")
}

// fromEntry is the slicer an entry starts, or why it cannot be used.
func (f *finder) fromEntry(recipe slicers.Recipe, entry desktopEntry) (slicers.Found, string) {
	install := slicers.Found{RecipeID: recipe.ID, Name: recipe.Name, From: "desktop entry " + entry.Path}
	if entry.Keys["Hidden"] == "true" {
		return install, "it is marked as removed (Hidden=true)"
	}
	if id := entry.Keys["X-Flatpak"]; id != "" {
		return f.flatpak(install, entry, id)
	}
	args, err := execArgs(entry.Keys["Exec"])
	if err != nil {
		return install, err.Error()
	}
	if len(args) > 1 {
		// A program started with arguments of its own - env with a
		// setting, a wrapper, another mode of the same program - is not
		// the slicer started with a model.
		return install, "it starts " + args[0] + " with arguments of its own (" + strings.Join(args[1:], " ") + ")"
	}
	program := args[0]
	if !strings.Contains(program, "/") {
		path, err := f.lookPath(program)
		if err != nil {
			return install, program + " is not on the path"
		}
		program = path
	}
	if !f.isProgram(program) {
		return install, program + " is not a program that can be run"
	}
	install.Program = program
	snap := entry.Keys["X-SnapInstanceName"]
	if snap == "" && strings.HasPrefix(program, "/snap/bin/") {
		snap, _, _ = strings.Cut(filepath.Base(program), ".")
	}
	switch {
	case snap != "":
		install.AppID, install.Form, install.Sandbox = snap, "Snap", slicers.SandboxSnap
		install.Version = f.snapVersion(snap)
	case strings.HasSuffix(strings.ToLower(program), ".appimage"):
		install.Form = "AppImage"
		install.Version = slicers.VersionIn(entry.Keys["X-AppImage-Version"])
		if install.Version == "" {
			install.Version = recipe.Linux.AppImageVersion(filepath.Base(program))
		}
	default:
		install.Version, install.Form = f.packaged(program)
	}
	return install, ""
}

// flatpak is a Flatpak's entry: started by its id, through the flatpak
// program, and known by the program Flatpak exports for it beside the
// entry, which tells one installation from another.
func (f *finder) flatpak(install slicers.Found, entry desktopEntry, id string) (slicers.Found, string) {
	apps := f.flatpakApps()[id]
	if len(apps) == 0 {
		return install, "Flatpak does not list " + id + " as installed"
	}
	installation := "system"
	if strings.HasPrefix(entry.Path, filepath.Join(f.home, ".local", "share", "flatpak")+"/") {
		installation = "user"
	}
	app := apps[0]
	for _, candidate := range apps {
		if candidate.Installation == installation {
			app = candidate
		}
	}
	program := ""
	applications := filepath.Dir(entry.Path)
	exports := filepath.Dir(filepath.Dir(applications))
	if filepath.Base(applications) == "applications" && filepath.Base(exports) == "exports" {
		if wrapper := filepath.Join(exports, "bin", id); f.exists(wrapper) {
			program = wrapper
		}
	}
	if program == "" {
		path, err := f.lookPath("flatpak")
		if err != nil {
			return install, "the flatpak program is not on the path"
		}
		program = path
	}
	install.Program, install.AppID, install.Sandbox = program, id, slicers.SandboxFlatpak
	install.Version = slicers.VersionIn(app.Version)
	install.Form = "Flatpak"
	if strings.EqualFold(app.Origin, "flathub") {
		install.Form = "Flathub"
	}
	return install, ""
}

// flatpakApps is `flatpak list` read once a scan, and only when an entry
// asks.
func (f *finder) flatpakApps() map[string][]flatpakApp {
	if f.flatpaks == nil {
		out, _ := f.run("flatpak", "list", "--app", "--columns=application,version,installation,origin")
		f.flatpaks = parseFlatpakList(out)
	}
	return f.flatpaks
}

func parseFlatpakList(out string) map[string][]flatpakApp {
	apps := map[string][]flatpakApp{}
	for _, line := range strings.Split(out, "\n") {
		fields := strings.Split(strings.TrimRight(line, "\r"), "\t")
		if len(fields) < 4 || fields[0] == "" {
			continue
		}
		app := flatpakApp{ID: fields[0], Version: fields[1], Installation: fields[2], Origin: fields[3]}
		apps[app.ID] = append(apps[app.ID], app)
	}
	return apps
}

func (f *finder) snapVersion(name string) string {
	if f.snaps == nil {
		out, _ := f.run("snap", "list")
		f.snaps = parseSnapList(out)
	}
	return slicers.VersionIn(f.snaps[name])
}

// parseSnapList reads `snap list`: a heading, then a snap a line, its
// name and its version first.
func parseSnapList(out string) map[string]string {
	snaps := map[string]string{}
	for i, line := range strings.Split(out, "\n") {
		fields := strings.Fields(line)
		if i == 0 || len(fields) < 2 {
			continue
		}
		snaps[fields[0]] = fields[1]
	}
	return snaps
}

// packaged is a program's version and form when a package of the
// distribution's holds it: the package manager says which, and its
// version.
func (f *finder) packaged(program string) (string, string) {
	form := "package"
	if f.distribution != "" {
		form = f.distribution + " package"
	}
	if out, err := f.run("dpkg-query", "-S", program); err == nil {
		name, _, ok := strings.Cut(strings.TrimSpace(strings.SplitN(out, "\n", 2)[0]), ": ")
		if ok && name != "" && !strings.Contains(name, " ") {
			name, _, _ = strings.Cut(name, ",")
			if version, err := f.run("dpkg-query", "-W", "-f=${Version}", name); err == nil {
				return slicers.VersionIn(version), form
			}
		}
	}
	if version, err := f.run("rpm", "-qf", "--queryformat", "%{VERSION}", program); err == nil {
		if version = slicers.VersionIn(version); version != "" {
			return version, form
		}
	}
	return "", ""
}

// osName is NAME in /etc/os-release's text, unquoted.
func osName(text string) string {
	for _, line := range strings.Split(text, "\n") {
		if value, ok := strings.CutPrefix(strings.TrimSpace(line), "NAME="); ok {
			if unquoted, err := strconv.Unquote(value); err == nil {
				return unquoted
			}
			return strings.Trim(value, `'"`)
		}
	}
	return ""
}

// What a Snap can read (snapNeeds) was measured on the test desktop with
// OrcaSlicer's: its home folder, outside the hidden folders at the top of
// it, through its home connection; a share open in Files, under
// /run/user/<uid>/gvfs, with nothing to connect; /mnt and /media only
// through removable-media, which no snap connects by itself. Dolphin's
// kio-fuse folder, and anywhere else, it cannot.
const (
	snapHome      = "home"
	snapRemovable = "removable-media"
)

// snapNeeds is the connection a Snap needs to read `path` ("" for none),
// or false when it cannot read it at all.
func snapNeeds(path, home string, uid int) (string, bool) {
	path = filepath.Clean(path)
	under := func(dir string) bool { return strings.HasPrefix(path, filepath.Clean(dir)+"/") }
	switch {
	case under("/run/user/" + strconv.Itoa(uid) + "/gvfs"):
		return "", true
	case home != "" && under(home):
		rest := strings.TrimPrefix(path, filepath.Clean(home)+"/")
		if strings.HasPrefix(rest, ".") {
			return "", false
		}
		return snapHome, true
	case under("/mnt"), under("/media"), under("/run/media"):
		return snapRemovable, true
	}
	return "", false
}

// connectedPlugs reads `snap connections <snap>`: the plugs of that snap
// that are connected, by interface.
func connectedPlugs(out, snap string) map[string]bool {
	connected := map[string]bool{}
	for _, line := range strings.Split(out, "\n") {
		fields := strings.Fields(line)
		if len(fields) < 3 {
			continue
		}
		name, plug, ok := strings.Cut(fields[1], ":")
		if ok && name == snap && fields[2] != "-" {
			connected[plug] = true
		}
	}
	return connected
}

// snapRefusal is why a Snap slicer cannot be handed these files, in the
// words the person sees, or "" when it can read every one. `plugs` is
// what `snap connections` said, nil when it could not be asked, in which
// case the slicer is left to try.
func snapRefusal(name, snap string, files []string, home string, uid int, plugs map[string]bool) string {
	for _, file := range files {
		need, ok := snapNeeds(file, home, uid)
		switch {
		case !ok:
			return name + " (Snap) cannot read this folder. Open the share in Files, or mount it under /mnt."
		case need == "" || plugs == nil || plugs[need]:
		case need == snapRemovable:
			return name + " (Snap) cannot read this folder. Run `sudo snap connect " + snap +
				":removable-media`, or open the share in Files."
		default:
			return name + " (Snap) cannot read your home folder. Run `sudo snap connect " + snap + ":" + need + "`."
		}
	}
	return ""
}

// flatpakArgs is how a Flatpak slicer is started with files: through the
// document portal, which hands the sandbox each file the person can read,
// wherever it is. Without it a Flathub slicer sees only the folders its
// permissions name, and given a path under /mnt PrusaSlicer exits without a
// window. `args` go before the files.
func flatpakArgs(id string, args, files []string) []string {
	out := []string{"run", "--file-forwarding", id}
	out = append(out, args...)
	out = append(out, "@@")
	out = append(out, files...)
	return append(out, "@@")
}
