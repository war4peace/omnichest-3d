// Package slicers finds the slicers installed on this computer and keeps
// the user's choices about them (architecture.md, "The helper").
//
// What a recipe holds is deliberately narrow: how Windows, a Linux
// desktop and a Mac name the program, what it is called, which model
// formats it opens, and the one flag that makes a second file land in the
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
	// Formats are model formats only. A slicer that also reads settings
	// files must not be handed one because the server said so.
	Formats      []string
	Technologies []string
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
	// Whether a slicer is tested is not here: it is ticked on the server's
	// My computers page, for every computer, and each wait brings the
	// ticks. A list built in here could only be changed by building the
	// helper again.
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

var (
	fdmFormats   = []string{"stl", "3mf", "obj", "step", "stp"}
	orcaFormats  = []string{"stl", "3mf", "obj", "step", "stp", "amf"}
	resinFormats = []string{"stl", "obj"}
)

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
	},
	{
		ID:   "cura",
		Name: "UltiMaker Cura",
		// "CURAND Runtime" must not match, which is why this is anchored and
		// needs the whole word.
		Match:        regexp.MustCompile(`(?i)^Ultimaker Cura(\s+[\d.]+.*)?$`),
		Programs:     []string{"UltiMaker-Cura.exe", "Ultimaker-Cura.exe", "Cura.exe"},
		Args:         []string{"--single-instance"},
		Formats:      []string{"stl", "3mf", "obj"},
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
		Match:        regexp.MustCompile(`(?i)^CHITUBOX(\s+(Basic|Pro))?(\s+V?[\d.]+.*)?$`),
		Programs:     []string{"CHITUBOX.exe"},
		Formats:      []string{"stl", "obj", "chitubox"},
		Technologies: []string{Resin},
	},
	{
		ID:           "lychee",
		Name:         "Lychee Slicer",
		Match:        regexp.MustCompile(`(?i)^LycheeSlicer(\s*-)?(\s+[\d.]+.*)?$`),
		Programs:     []string{"LycheeSlicer.exe"},
		Formats:      []string{"stl", "obj", "3mf", "lys"},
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
		ID:           "orcaslicer",
		Name:         "OrcaSlicer",
		Match:        regexp.MustCompile(`(?i)^OrcaSlicer(\s+[\d.]+.*)?$`),
		Programs:     []string{"orca-slicer.exe"},
		Formats:      orcaFormats,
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
		Formats:      fdmFormats,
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
	},
	{
		ID:   "crealityprint",
		Name: "Creality Print",
		// Creality Print 5 and older are a different program under the
		// same name, so only 6 and later count.
		Match:        regexp.MustCompile(`(?i)^Creality ?Print([- ]\d+)?(\s+[\d.]+.*)?$`),
		Programs:     []string{"CrealityPrint.exe"},
		Formats:      fdmFormats,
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

// FormatsFor is what a custom slicer gets by default.
func FormatsFor(technology string) []string {
	if technology == Resin {
		return append([]string{}, resinFormats...)
	}
	return append([]string{}, fdmFormats...)
}
