// Package slicers finds the slicers installed on this computer and keeps
// the user's choices about them (architecture.md, "The helper").
//
// What a recipe holds is deliberately narrow: how Windows, a Linux
// desktop and a Mac name the program, what it is called, which models and
// sliced files it opens, and the one flag that makes a second file land in the
// window that is already open.
// The server never adds to this list; the user can, with "Add a slicer…".
package slicers

import "regexp"

// Technologies.
const (
	FDM   = "fdm"
	Resin = "resin"
)

// Recipe is one slicer this helper knows how to find and start.
type Recipe struct {
	ID string
	// Name is how the slicer is shown. The version is kept separately.
	Name string
	// Match is tried against an uninstall entry's DisplayName. It allows
	// a version after the name, and nothing else.
	Match *regexp.Regexp
	// Exclude drops an entry that matched but is not the program itself,
	// such as PrusaSlicer's G-code viewer.
	Exclude *regexp.Regexp
	// Programs are the executable names, in the spelling the installer
	// uses. The first one found wins.
	Programs []string
	// Args go before the file. `--single-instance` is what sends a file
	// into a window that is already open - in the PrusaSlicer line ONLY.
	// The Bambu Studio line (OrcaSlicer and everything forked from either)
	// rewrote the command line and rejects it: "Invalid option
	// --single-instance", and the slicer never starts (measured on
	// OrcaSlicer 2.4.3.0). An argument a slicer does not know costs the
	// whole launch; one left out costs at most a second window. So an
	// untested recipe carries none.
	Args []string
	// Formats are models and files sliced for a printer, and nothing else. A
	// slicer that also reads settings files must not be handed one because the
	// server said so. A sliced format is here only if the slicer showed a file
	// of it on one of the test computers, or its maker documents it.
	Formats      []string
	Technologies []string
	// Viewer is the slicer's own viewer of sliced files, if that is the same
	// program started another way.
	Viewer *Viewer
	// Schemes are link schemes whose command may name the program.
	Schemes []string
	// VendorKeys are HKLM\Software keys holding an install folder.
	VendorKeys []string
	// Packages are the package family names of the slicer's Microsoft
	// Store listing. A Store install leaves no uninstall entry, no App
	// Paths entry and no program where desktop programs go, so it is only
	// ever found this way.
	//
	// MEASURED, NEVER GUESSED. A family ends in a hash of the publisher's
	// certificate, which cannot be worked out without the listing - and
	// that hash is also why a family is safe to trust: somebody else's
	// package called "OrcaSlicer" has a different one, and is not picked
	// up. Add one when somebody has the Store version installed.
	Packages []string
	// MinMajor drops older versions that are a different program under
	// the same name, such as Creality Print before 6.
	MinMajor int
	// Linux is how a Linux desktop names the slicer where Match does not
	// already (Linux).
	Linux Linux
	// Mac are the app identifiers the slicer has on a Mac, in its Info.plist,
	// which Spotlight finds it by. MEASURED, NEVER GUESSED, as the Store's
	// package families and Linux's names are: on the test Mac. macOS takes
	// them without regard to case.
	Mac []string
	// MacArgs is a slicer whose Mac app reads the files only from its
	// command line, and ignores those that macOS hands to an app. Each start
	// is then a program of its own (macdesk).
	MacArgs bool
	// Whether a slicer is tested is not here: it is ticked on the server's
	// Computers page, for every computer, and each wait brings the
	// ticks. A list built in here could only be changed by building the
	// helper again.
}

// Viewer is a program that shows sliced files and is part of a slicer:
// PrusaSlicer's G-code Viewer is PrusaSlicer, started with an argument. It
// is found with its slicer, and it is the same installation: the one
// that "Use ..." picks. It has a name and an id of its own, so the page
// names the window that opens, and a tick turns it off alone.
type Viewer struct {
	ID   string
	Name string
	// Args replace the slicer's own. A Mac needs none: handed a sliced file,
	// PrusaSlicer.app starts its viewer by itself (measured).
	Args    []string
	Formats []string
}

// Linux is what a Linux desktop calls a slicer, beyond Match, which a
// desktop entry's Name= is held against as well: the name a slicer's
// maker gives it is the same in an uninstall entry and in a desktop
// entry, and Match takes it whole, so GNOME's Orca screen reader is not
// OrcaSlicer. MEASURED, NEVER GUESSED, as the Store's package families
// are.
type Linux struct {
	// Entries are desktop entry names Match does not take, matched whole,
	// in any case.
	Entries []string
	// AppImage matches the file name of the AppImage the slicer's maker
	// publishes, which has no desktop entry until somebody makes one. A
	// group named "version" says where the slicer's version is, where
	// the name holds another number before it (AppImageVersion).
	AppImage *regexp.Regexp
}

// Sliced3MF is the format of a sliced plate in the container of a 3MF, as
// Bambu Studio saves one: G-code, with no model in it. It is a format apart
// from "3mf": PrusaSlicer opens a .3mf and refuses a .gcode.3mf.
const Sliced3MF = "gcode.3mf"

var (
	fdmFormats   = []string{"stl", "3mf", "obj", "step", "stp"}
	orcaFormats  = []string{"stl", "3mf", "obj", "step", "stp", "amf"}
	resinFormats = []string{"stl", "obj"}
	// gcodeEndings are the three names of plain G-code.
	gcodeEndings = []string{"gcode", "gco", "g"}

	// What "Add a slicer…" offers: models, then the files that a program for
	// this kind of printer may open sliced. The server's own list of sliced
	// formats is longer (PRINT_FILE_EXTS): the ones left out belong to a
	// maker's one program.
	modelFormats = []string{"stl", "3mf", "obj", "step", "stp", "amf", "ply", "glb", "lys", "chitubox"}
	slicedFDM    = []string{"gcode", "gco", "g", "bgcode", Sliced3MF, "ufp"}
	// uvtoolsFormats are the files UVtools lists itself, in the desktop entry
	// of its Linux packages (version 7.2.5), in that order.
	uvtoolsFormats = []string{"sl1", "sl1s", "photon", "cbddlp", "ctb", "photons", "phz", "pws", "pw0", "pwx",
		"dlp", "dl2p", "pwmx", "pmx2", "pwmb", "px6s", "pwmo", "pm3n", "pm4n", "pwms", "pwma", "pmsq", "pm3", "pm3m",
		"pm3r", "pm5", "pm5s", "m5sp", "pwc", "pm4u", "pm7", "pm7m", "pwsz", "pp1", "pp1m", "cws", "n4", "n7",
		"lgs", "lgs30", "lgs120", "lgs4k", "vdt", "cxdlp", "cxdlpv4", "nanodlp", "fdg", "goo", "prz", "zcode", "jxs",
		"zcodex", "mdlp", "gr1", "svgx", "qdt", "osla", "osf", "vlr", "uvj"}
	slicedResin = []string{"ctb", "cbddlp", "photon", "phz", "pws", "pw0", "pwmx", "pwmo", "pwma", "pwms",
		"pwmb", "pm3", "pm3m", "pm3r", "pm4n", "pm5", "pm5s", "sl1", "sl1s", "goo", "prz", "cxdlp", "fdg", "jxs", "cws"}
)

// with is `formats` and `more` in a list of its own.
func with(formats []string, more ...string) []string {
	return append(append([]string{}, formats...), more...)
}

// Recipes is every slicer this helper knows, in the order it shows them.
var Recipes = []Recipe{
	{
		ID:           "prusaslicer",
		Name:         "PrusaSlicer",
		Match:        regexp.MustCompile(`(?i)^PrusaSlicer(\s+[\d.]+.*)?$`),
		Exclude:      regexp.MustCompile(`(?i)g-?code`),
		Programs:     []string{"prusa-slicer.exe"},
		Args:         []string{"--single-instance"},
		Formats:      orcaFormats,
		Technologies: []string{FDM},
		Schemes:      []string{"prusaslicer"},
		// On Linux, Ubuntu's package and Flathub's both name their entry
		// "PrusaSlicer", which Match takes. --single-instance is given there too:
		// without it each launch opens a second PrusaSlicer. Its identifier ends in
		// a slash, as it ships.
		Mac: []string{"com.prusa3d.slic3r/"},
		// Documented by Prusa Research, and measured with PrusaSlicer 2.9.6 and
		// 2.9.7: Ubuntu's package, Flathub's and the Mac's.
		Viewer: &Viewer{ID: "prusa-gcodeviewer", Name: "PrusaSlicer G-code Viewer",
			Args: []string{"--gcodeviewer"}, Formats: with(gcodeEndings, "bgcode")},
	},
	{
		ID:   "cura",
		Name: "UltiMaker Cura",
		// "CURAND Runtime" must not match, which is why this is anchored and
		// needs the whole word.
		Match:    regexp.MustCompile(`(?i)^Ultimaker Cura(\s+[\d.]+.*)?$`),
		Programs: []string{"UltiMaker-Cura.exe", "Ultimaker-Cura.exe", "Cura.exe"},
		Args:     []string{"--single-instance"},
		// Measured with 5.14.0 on Linux and on the Mac, except .ufp, which is
		// UltiMaker's own. Its .gco and .dae are refused there. An .x3d is read
		// in meters, as its standard says.
		Formats: []string{"stl", "3mf", "obj", "amf", "ply", "glb", "gltf", "x3d",
			"gcode", "g", "ufp"},
		Technologies: []string{FDM},
		Schemes:      []string{"cura", "slicer"},
		// UltiMaker-Cura-5.14.0-linux-X64.AppImage, from UltiMaker's own
		// page; --single-instance hands a model to the open Cura there
		// too, which replaces its plate, as on Windows.
		Linux: Linux{AppImage: regexp.MustCompile(`(?i)^UltiMaker-Cura-\d[\w.+-]*\.AppImage$`)},
		Mac:   []string{"nl.ultimaker.cura_UltiMaker_Cura"},
	},
	{
		ID:   "chitubox",
		Name: "CHITUBOX",
		// A folder can be "CHITUBOX  V1.9.5", with two spaces and
		// no DisplayVersion at all.
		Match:    regexp.MustCompile(`(?i)^CHITUBOX(\s+(Basic|Pro))?(\s+V?[\d.]+.*)?$`),
		Programs: []string{"CHITUBOX.exe"},
		// Measured with 1.4.1 on the Mac. Of a .3mf it shows an object with no
		// size, it ends at a .photon, and it opens no .pws, .pw0, .pm3m or .sl1.
		Formats: []string{"stl", "obj", "glb", "gltf", "chitubox",
			"ctb", "cbddlp", "phz", "pwmx", "pwmo", "pwma"},
		Technologies: []string{Resin},
		Mac:          []string{"com.cbd.chitubox2025"},
		MacArgs:      true,
	},
	{
		ID:           "lychee",
		Name:         "Lychee Slicer",
		Match:        regexp.MustCompile(`(?i)^LycheeSlicer(\s*-)?(\s+[\d.]+.*)?$`),
		Programs:     []string{"LycheeSlicer.exe"},
		Formats:      []string{"stl", "obj", "3mf", "glb", "lys", "lyt"},
		Technologies: []string{Resin},
		Schemes:      []string{"lycheeslicer"},
		// Opened through the helper on Windows; a second file went into the
		// same window. LycheeSlicer-8.0.5-linux-x86_64.GLIBC-235.AppImage, as
		// Mango 3D serves it, which hands a second start to the running copy
		// itself.
		Linux: Linux{AppImage: regexp.MustCompile(`(?i)^LycheeSlicer-\d[\w.+-]*\.AppImage$`)},
		Mac:   []string{"co.lychee.lycheeslicer"},
	},
	{
		ID:   "uvtools",
		Name: "UVtools",
		// No slicer: it shows, checks and repairs files sliced for a resin
		// printer. It REWRITES some older ones as it opens them, without asking:
		// a .photon, a .cbddlp and a .phz had other bytes afterward (measured
		// with 7.2.5). It opens the library's file all the same, and the
		// manual warns of it.
		Match:        regexp.MustCompile(`(?i)^UVtools(\s+v?[\d.]+.*)?$`),
		Programs:     []string{"UVtools.exe"},
		Formats:      uvtoolsFormats,
		Technologies: []string{Resin},
		// Its installer writes InstallDir there.
		VendorKeys: []string{`UVtools`},
		// The .deb's entry is named "UVtools", which Match takes, and the
		// AppImage is UVtools_linux-x64_v7.2.5.AppImage.
		Linux: Linux{AppImage: regexp.MustCompile(`(?i)^UVtools_linux-[\w.+-]*\.AppImage$`)},
		// The app ignores a file that macOS hands over, and opens one on its
		// command line.
		Mac:     []string{"pt.ptrtech.UVtools"},
		MacArgs: true,
	},
	{
		ID:       "orcaslicer",
		Name:     "OrcaSlicer",
		Match:    regexp.MustCompile(`(?i)^OrcaSlicer(\s+[\d.]+.*)?$`),
		Programs: []string{"orca-slicer.exe"},
		// Its own .gcode.3mf opens; of Bambu Studio's it says that it cannot
		// process the G-code.
		Formats:      with(orcaFormats, "gcode", Sliced3MF),
		Technologies: []string{FDM},
		Schemes:      []string{"orcaslicer"},
		// Measured on Windows: version 2.4.3.0, one full-trust application
		// running orca-slicer.exe, and no execution alias.
		Packages: []string{"OrcaSlicer.OrcaSlicer_3qd7h69xpne0g"},
		// The Snap (orca-slicer) and Flathub's com.orcaslicer.OrcaSlicer
		// name their entries "OrcaSlicer", which Match takes.
		Mac: []string{"com.orcaslicer.OrcaSlicer"},
	},
	{
		ID:           "bambustudio",
		Name:         "Bambu Studio",
		Match:        regexp.MustCompile(`(?i)^Bambu Studio(\s+[\d.]+.*)?$`),
		Programs:     []string{"bambu-studio.exe"},
		Formats:      with(fdmFormats, "gcode", Sliced3MF),
		Technologies: []string{FDM},
		Schemes:      []string{"bambustudio"},
		// Flathub's com.bambulab.BambuStudio names its entry without the
		// space.
		Linux: Linux{Entries: []string{"BambuStudio"}},
		Mac:   []string{"com.bambulab.bambu-studio"},
	},
	{
		ID:           "superslicer",
		Name:         "SuperSlicer",
		Match:        regexp.MustCompile(`(?i)^SuperSlicer(\s+[\d.]+.*)?$`),
		Programs:     []string{"superslicer.exe"},
		Args:         []string{"--single-instance"},
		Formats:      orcaFormats,
		Technologies: []string{FDM},
		VendorKeys:   []string{`SuperSlicer`},
		// SuperSlicer-ubuntu_20.04-2.5.59.13.AppImage and its -gtk2- twin,
		// from its maker's releases, the only Linux form besides a plain
		// archive; neither Flathub nor Snap has it. The Ubuntu release in the
		// name comes first, so the group says which number is SuperSlicer's.
		// --single-instance adds a second model to the open window there too.
		Linux: Linux{AppImage: regexp.MustCompile(
			`(?i)^SuperSlicer-ubuntu_[\d.]+(-gtk2)?-(?P<version>\d+(\.\d+)+)\.AppImage$`)},
		// Measured with 2.5.59.13's AppImage, which opens no .bgcode.
		Viewer: &Viewer{ID: "superslicer-gcodeviewer", Name: "SuperSlicer G-code Viewer",
			Args: []string{"--gcodeviewer"}, Formats: gcodeEndings},
	},
	{
		ID:   "crealityprint",
		Name: "Creality Print",
		// Creality Print 5 and older are a different program under the
		// same name, so only 6 and later count.
		Match:        regexp.MustCompile(`(?i)^Creality ?Print([- ]\d+)?(\s+[\d.]+.*)?$`),
		Programs:     []string{"CrealityPrint.exe"},
		Formats:      with(fdmFormats, "gcode"),
		Technologies: []string{FDM},
		Schemes:      []string{"crealityprintlink"},
		MinMajor:     6,
		// CrealityPrint-V7.3.3.6465-x86_64-Release.AppImage, from its
		// maker's releases, which have also carried the Ubuntu release
		// and "wayland" before the V. Its maker's own Flatpak and a
		// Snap name their entries "CrealityPrint", which Match takes.
		Linux: Linux{AppImage: regexp.MustCompile(
			`(?i)^CrealityPrint-[\w.-]*?V(?P<version>\d+(\.\d+)+)-[\w.-]*\.AppImage$`)},
	},
	{
		ID:           "elegooslicer",
		Name:         "ElegooSlicer",
		Match:        regexp.MustCompile(`(?i)^Elegoo ?Slicer(\s+[\d.]+.*)?$`),
		Programs:     []string{"elegoo-slicer.exe"},
		Formats:      fdmFormats,
		Technologies: []string{FDM},
		Schemes:      []string{"elegooslicer"},
	},
	{
		ID:           "anycubicslicernext",
		Name:         "Anycubic Slicer Next",
		Match:        regexp.MustCompile(`(?i)^Anycubic ?Slicer ?Next(\s+[\d.]+.*)?$`),
		Programs:     []string{"AnycubicSlicerNext.exe", "anycubic-slicer-next.exe"},
		Formats:      fdmFormats,
		Technologies: []string{FDM},
	},
	{
		ID:           "snapmakerorca",
		Name:         "Snapmaker Orca",
		Match:        regexp.MustCompile(`(?i)^Snapmaker[ _]Orca(\s+[\d.]+.*)?$`),
		Programs:     []string{"snapmaker-orca.exe"},
		Formats:      fdmFormats,
		Technologies: []string{FDM},
		Schemes:      []string{"snapmaker-orca"},
	},
	{
		ID:           "qidistudio",
		Name:         "QIDI Studio",
		Match:        regexp.MustCompile(`(?i)^QIDI ?Studio(\s+[\d.]+.*)?$`),
		Programs:     []string{"qidi-studio.exe"},
		Formats:      fdmFormats,
		Technologies: []string{FDM},
	},
	{
		ID:           "flashforge",
		Name:         "Flash Studio",
		Match:        regexp.MustCompile(`(?i)^(Orca-Flashforge|Flash ?Studio)(\s+[\d.]+.*)?$`),
		Programs:     []string{"flash studio.exe", "flash-studio.exe", "orca-flashforge.exe"},
		Formats:      fdmFormats,
		Technologies: []string{FDM},
	},
}

// RecipeByID finds a recipe.
func RecipeByID(id string) (Recipe, bool) {
	for _, r := range Recipes {
		if r.ID == id {
			return r, true
		}
	}
	return Recipe{}, false
}

// OfferedFormats is what the user picks from for a slicer added by hand.
func OfferedFormats(technology string) []string {
	if technology == Resin {
		return with(modelFormats, slicedResin...)
	}
	return with(modelFormats, slicedFDM...)
}

// FormatsFor is what a custom slicer gets by default.
func FormatsFor(technology string) []string {
	if technology == Resin {
		return append([]string{}, resinFormats...)
	}
	return append([]string{}, fdmFormats...)
}
