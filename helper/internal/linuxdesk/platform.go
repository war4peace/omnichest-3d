package linuxdesk

import (
	"strings"
	"unicode"

	"omnichest3d/helper/internal/desktop"
)

// Linux is what the helper says and offers on a Linux desktop that it
// says differently on Windows (desktop.Platform).
var Linux = desktop.Platform{
	Name:            "linux",
	UnnamedComputer: "Linux PC",
	// GNOME's top bar, Plasma's panel: the tray icon sits in one or the
	// other.
	TrayPlace:     "in the top bar or panel",
	FolderExample: "/mnt/tower/3DPrinting/Models",
	// A share that is not open cannot be found, and opening it is the
	// person's to do.
	NotFound: "None of the shares this computer has open holds it. Open the share " +
		"in Files first, or mount it, then choose this line again in " +
		"the helper's menu.",
	// An AppImage a browser saved is not allowed to run until its
	// Properties say it may.
	NotAProgram: "is not allowed to run as a program",
	// Files on GNOME, Dolphin on Plasma: whichever answers FileManager1.
	FileManager:  "the file manager",
	StartAtLogin: "Start at login",
	// The desktop decides which window is in front, and brought every
	// slicer and Files forward in tests on both.
	BringToFront: false,
	// No list of installed programs to remove the helper from.
	RemoveInMenu: true,
	// Files and Dolphin open a share, each with its own sign-in.
	OpensShares: true,
	// GNOME shows a slicer's own menu, inside Slicers, as a strip one line
	// tall that scrolls.
	ChoicesInline: true,
}

// platformOn is Linux on the desktop XDG_CURRENT_DESKTOP names, a list
// such as "ubuntu:GNOME". GNOME unfolds a menu inside the one it is in,
// and stops at the height of the screen: with the helper's own lines
// around it, a third one was measured there with no height at all, for
// three printers as for sixty.
func platformOn(desktops string) desktop.Platform {
	platform := Linux
	for _, name := range strings.Split(desktops, ":") {
		if strings.EqualFold(name, "GNOME") || strings.EqualFold(name, "GNOME-Classic") {
			platform.PrintersInline = true
		}
	}
	return platform
}

// menuLabel is a label as the desktop's menu shows it. An underscore
// marks the next letter as the item's access key there, and is not
// shown - "stl_lib" would read "stllib" - so each is doubled, which
// shows one; a control character becomes a space.
func menuLabel(label string) string {
	label = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return ' '
		}
		return r
	}, label)
	return strings.ReplaceAll(label, "_", "__")
}

// hasPixels reads a StatusNotifierItem's IconPixmap as the bus hands it
// over, a(iiay): whether one of its pictures has a width, a height and
// the bytes for them. fyne.io/systray publishes an empty one, 0 by 0,
// when it had no picture yet (republish).
func hasPixels(value any) bool {
	pictures, ok := value.([][]any)
	if !ok {
		return false
	}
	for _, picture := range pictures {
		if len(picture) != 3 {
			continue
		}
		w, wok := picture[0].(int32)
		h, hok := picture[1].(int32)
		data, dok := picture[2].([]byte)
		if wok && hok && dok && w > 0 && h > 0 && len(data) >= int(w)*int(h)*4 {
			return true
		}
	}
	return false
}

// shape is the menu's layout without its words: what a separator, a
// ticked item, an item and a submenu are, where. Two menus of one shape
// are updated in place, item by item; a new shape is drawn again from
// nothing. A tick counts: the desktop draws a tickable item with a box,
// so an item is made tickable only while it is ticked, which is how
// Windows draws it, with nothing beside an item that is not.
func shape(items []desktop.MenuItem) string {
	var b strings.Builder
	for _, item := range items {
		switch {
		case item.Separator:
			b.WriteByte('-')
		case item.Checked:
			b.WriteByte('x')
		default:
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
