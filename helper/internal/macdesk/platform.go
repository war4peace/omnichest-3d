package macdesk

import (
	"strings"
	"unicode"

	"omnichest3d/helper/internal/desktop"
)

// Mac is what the helper says and offers on a Mac that it says
// differently on Windows (desktop.Platform).
var Mac = desktop.Platform{
	// Go's own name for the Mac, which the User-Agent carries too
	// (buildinfo).
	Name:            "darwin",
	UnnamedComputer: "Mac",
	TrayPlace:       "in the menu bar",
	FolderExample:   "/Volumes/Software/3DPrinting/Models",
	// The words for a share that is not open, the Mac's way.
	NotFound: "None of the shares this Mac has open holds it. Open the share in " +
		"Finder first (Go › Connect to Server…), then choose this line again " +
		"in the helper's menu.",
	NotAProgram:  "is not an app",
	FileManager:  "Finder",
	StartAtLogin: "Start at login",
	// macOS brought every slicer's window and Finder forward by itself
	// in tests on a Mac.
	BringToFront: false,
	// Dragging an app to the Bin leaves its launch agent and its key
	// behind, so the menu removes it.
	RemoveInMenu: true,
	// NetFS opens a share again as Finder does, from the keychain, or
	// with macOS's sign-in where it has no password (Desktop.OpenShare).
	OpensShares: true,
	// A Mac's menus open beside one another, three deep or more.
	ChoicesInline: false,
	// A download in a browser is marked, and an app marked as downloaded brings
	// macOS's six steps up again, so the helper fetches its own update and
	// installs it (Desktop.StartUpdate).
	UpdatesItself: true,
	// macOS's question at the helper's first connection: while it is
	// unanswered every connection fails at once, "no route to host".
	CannotReach: "If macOS asked whether OmniChest 3D Helper may find devices on " +
		"local networks, press Allow, then try the address again. If it did not ask, " +
		"turn OmniChest 3D Helper off and on again in " + localNetwork + ".",
	// Seen after an update: the switch on, macOS's own log saying
	// "allowed", and every connection refused until the switch was turned
	// off and on. Starting the helper again changed nothing.
	Refused: desktop.Refusal{
		Line: "macOS may be blocking the helper: turn its Local Network switch off and on",
		Notice: "macOS may be blocking the helper from your network. In " + localNetwork +
			", turn OmniChest 3D Helper off and on again.",
	},
}

// localNetwork is where macOS keeps the switch of each app it has asked
// about.
const localNetwork = "System Settings › Privacy & Security › Local Network"

// menuLabel is a label as the menu bar shows it: a control character
// becomes a space. A Mac's menus mark no access keys, so an underscore
// stays as it is, which Linux's do not (linuxdesk).
func menuLabel(label string) string {
	return strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return ' '
		}
		return r
	}, label)
}

// shape is the menu's layout without its words, greys or ticks: where a
// separator, an item and a submenu are. Two menus of one shape are
// updated in place, item by item, ticks included, since every item of a
// Mac's menu can carry a tick; a new shape is drawn again from nothing.
func shape(items []desktop.MenuItem) string {
	var b strings.Builder
	for _, item := range items {
		if item.Separator {
			b.WriteByte('-')
		} else {
			b.WriteByte('o')
		}
		if len(item.Children) > 0 {
			b.WriteByte('(')
			b.WriteString(shape(item.Children))
			b.WriteByte(')')
		}
	}
	return b.String()
}
