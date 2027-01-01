package macdesk

import (
	"bytes"
	"encoding/xml"
	"errors"
	"fmt"
	"io/fs"
	"path/filepath"
	"strings"

	"omnichest3d/helper/internal/slicers"
)

// Finding the slicers on a Mac. A Mac app names itself by an app identifier,
// in its Info.plist, which Spotlight indexes: `mdfind` finds each slicer by it
// wherever it is, PrusaSlicer in the folder its disk image puts it in
// included, and the Applications folders are looked through as well, for a Mac
// whose Spotlight is switched off or has not indexed a new app yet. Every app
// is then checked on disk and read: macOS's list of apps keeps ones that are
// gone (measured).
//
// Only the Applications folders are ever read (inApplications). Elsewhere an
// app can be on a share, in a disk image, or in Downloads, Desktop or
// Documents, and reading any of those brings a question of macOS's up, naming
// the helper, again after every update of an app signed the basic way.
// Spotlight names such an app; the log says why it was passed over.

// recipeForApp is the slicer whose app identifier `id` is. macOS takes
// identifiers without regard to case, and so does this.
func recipeForApp(id string) (slicers.Recipe, bool) {
	for _, recipe := range slicers.Recipes {
		for _, known := range recipe.Mac {
			if strings.EqualFold(known, id) {
				return recipe, true
			}
		}
	}
	return slicers.Recipe{}, false
}

// applicationsFolders are where Mac apps are installed: the Mac's, and
// the person's own.
func applicationsFolders(home string) []string {
	folders := []string{"/Applications"}
	if filepath.IsAbs(home) {
		if own := filepath.Join(home, "Applications"); own != folders[0] {
			folders = append(folders, own)
		}
	}
	return folders
}

// inApplications is whether `path` is inside one of the Applications
// folders: the only places an app is read from.
func inApplications(path, home string) bool {
	if !filepath.IsAbs(path) {
		return false
	}
	path = filepath.Clean(path)
	for _, folder := range applicationsFolders(home) {
		if strings.HasPrefix(path, folder+"/") {
			return true
		}
	}
	return false
}

// appInfo is what an app's Info.plist says about it, as far as finding a
// slicer needs.
type appInfo struct {
	// ID is CFBundleIdentifier, the app identifier.
	ID string
	// Version is CFBundleShortVersionString, the version the app shows:
	// "2.5.3", or PrusaSlicer's "PrusaSlicer PrusaSlicer-2.9.7". Lychee
	// states none, and its CFBundleVersion, "1.0", is not its version
	// (8.0.5), so CFBundleVersion is never taken for one.
	Version string
	// Executable is CFBundleExecutable, the program in Contents/MacOS.
	Executable string
}

// errNotAPlist: what was read is not a property list this can read.
var errNotAPlist = errors.New("it is not a property list")

// binaryPlist is how a binary property list starts. Every slicer's
// Info.plist measured was XML; Apple's own apps' can be binary, and so
// can any other app's.
var binaryPlist = []byte("bplist")

// parseInfo reads an Info.plist, `toXML` turning a binary one into XML
// first: macOS's plutil on a Mac.
func parseInfo(data []byte, toXML func([]byte) ([]byte, error)) (appInfo, error) {
	if bytes.HasPrefix(data, binaryPlist) {
		if toXML == nil {
			return appInfo{}, errNotAPlist
		}
		converted, err := toXML(data)
		if err != nil {
			return appInfo{}, err
		}
		data = converted
	}
	values, err := plistStrings(data)
	if err != nil {
		return appInfo{}, err
	}
	return appInfo{
		ID:         values["CFBundleIdentifier"],
		Version:    values["CFBundleShortVersionString"],
		Executable: values["CFBundleExecutable"],
	}, nil
}

// plistStrings is the text of every string in an XML property list's top
// dictionary, by its key. Anything else - a number, a list, a dictionary
// inside it - is passed over.
func plistStrings(data []byte) (map[string]string, error) {
	decoder := xml.NewDecoder(bytes.NewReader(data))
	if err := enter(decoder, "plist"); err != nil {
		return nil, err
	}
	if err := enter(decoder, "dict"); err != nil {
		return nil, err
	}
	values := map[string]string{}
	key := ""
	for {
		token, err := decoder.Token()
		if err != nil {
			return nil, fmt.Errorf("%w: %v", errNotAPlist, err)
		}
		switch t := token.(type) {
		case xml.EndElement:
			// The top dictionary's end.
			return values, nil
		case xml.StartElement:
			switch {
			case t.Name.Local == "key":
				if err := decoder.DecodeElement(&key, &t); err != nil {
					return nil, fmt.Errorf("%w: %v", errNotAPlist, err)
				}
				continue
			case t.Name.Local == "string" && key != "":
				var value string
				if err := decoder.DecodeElement(&value, &t); err != nil {
					return nil, fmt.Errorf("%w: %v", errNotAPlist, err)
				}
				if _, seen := values[key]; !seen {
					values[key] = value
				}
			default:
				if err := decoder.Skip(); err != nil {
					return nil, fmt.Errorf("%w: %v", errNotAPlist, err)
				}
			}
			key = ""
		}
	}
}

// enter reads up to the start of the element `name`, past the XML
// declaration, the DOCTYPE, comments and white space.
func enter(decoder *xml.Decoder, name string) error {
	for {
		token, err := decoder.Token()
		if err != nil {
			return fmt.Errorf("%w: %v", errNotAPlist, err)
		}
		switch t := token.(type) {
		case xml.StartElement:
			if t.Name.Local != name {
				return fmt.Errorf("%w: <%s> where <%s> was expected", errNotAPlist, t.Name.Local, name)
			}
			return nil
		case xml.EndElement:
			return fmt.Errorf("%w: </%s> where <%s> was expected", errNotAPlist, t.Name.Local, name)
		}
	}
}

// appFinder is what finding the slicers needs from the Mac, so it can be
// tried against a Mac made up for a test.
type appFinder struct {
	home string
	// spotlight is every app Spotlight knows by the identifier `id`.
	spotlight func(id string) []string
	// list is the names of the folders in an Applications folder, or in a
	// folder in one (listApplications).
	list func(dir string) []string
	// info is the Info.plist of the app at `app`, in an Applications
	// folder (readAppPlist).
	info func(app string) ([]byte, error)
	// toXML turns a binary property list into XML.
	toXML func([]byte) ([]byte, error)
	// isProgram is whether a file is there and allowed to run.
	isProgram func(path string) bool
}

// appCandidate is an app that may be a slicer: where it is, where it was
// found, and the recipe Spotlight found it for, if it did.
type appCandidate struct {
	path, from string
	recipe     *slicers.Recipe
}

// find is every slicer this Mac has, newest first within each, and what
// looked like one and was passed over, with the reason.
func (f appFinder) find() ([]slicers.Found, []slicers.Skipped) {
	var candidates []appCandidate
	seen := map[string]bool{}
	add := func(candidate appCandidate) {
		candidate.path = filepath.Clean(candidate.path)
		if !seen[candidate.path] {
			seen[candidate.path] = true
			candidates = append(candidates, candidate)
		}
	}
	for _, recipe := range slicers.Recipes {
		for _, id := range recipe.Mac {
			for _, path := range f.spotlight(id) {
				add(appCandidate{path: path, from: "Spotlight", recipe: &recipe})
			}
		}
	}
	// The Applications folders, and the folders in them: PrusaSlicer's
	// disk image puts it in one of its own.
	for _, folder := range applicationsFolders(f.home) {
		for _, name := range f.list(folder) {
			if isApp(name) {
				add(appCandidate{path: filepath.Join(folder, name), from: folder})
				continue
			}
			for _, inner := range f.list(filepath.Join(folder, name)) {
				if isApp(inner) {
					add(appCandidate{path: filepath.Join(folder, name, inner), from: folder})
				}
			}
		}
	}

	var found []slicers.Found
	var skipped []slicers.Skipped
	for _, candidate := range candidates {
		install, recipe, why := f.check(candidate)
		switch {
		case why == "":
			found = append(found, install)
		case recipe != nil:
			// Only what was found as a slicer is any of the log's business:
			// every other app in the Applications folders is passed over
			// without a word.
			skipped = append(skipped, slicers.Skipped{Recipe: recipe.Name, Where: candidate.path, Why: why})
		}
	}
	gathered, older := slicers.Gather(found)
	return gathered, append(skipped, older...)
}

// check is the slicer the app at `candidate` is, or why it cannot be
// used, with the recipe it looked like, if any.
func (f appFinder) check(candidate appCandidate) (slicers.Found, *slicers.Recipe, string) {
	recipe := candidate.recipe
	if !inApplications(candidate.path, f.home) {
		return slicers.Found{}, recipe, "it is not in an Applications folder, so it is not read: move it to Applications"
	}
	data, err := f.info(candidate.path)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return slicers.Found{}, recipe, "it is not there any more"
		}
		return slicers.Found{}, recipe, "its Info.plist could not be read: " + err.Error()
	}
	info, err := parseInfo(data, f.toXML)
	if err != nil {
		return slicers.Found{}, recipe, "its Info.plist could not be read: " + err.Error()
	}
	actual, ok := recipeForApp(info.ID)
	if !ok {
		return slicers.Found{}, recipe, "it is " + quoted(info.ID) + " now"
	}
	exe := info.Executable
	if exe == "" || exe == "." || exe == ".." || strings.Contains(exe, "/") {
		return slicers.Found{}, &actual, "its Info.plist names no program"
	}
	if program := filepath.Join(candidate.path, "Contents", "MacOS", exe); !f.isProgram(program) {
		return slicers.Found{}, &actual, program + " is not a program that can be run"
	}
	started := startedAsApp
	if actual.MacArgs {
		started = startedWithFiles
	}
	return slicers.Found{
		RecipeID: actual.ID,
		Name:     actual.Name,
		Version:  slicers.VersionIn(info.Version),
		Program:  candidate.path,
		Sandbox:  started,
		From:     candidate.from,
	}, &actual, ""
}

// quoted is an app identifier as the log shows it, or says there is none.
func quoted(id string) string {
	if id == "" {
		return "an app with no identifier"
	}
	return fmt.Sprintf("%q", id)
}
