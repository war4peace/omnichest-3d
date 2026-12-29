package winapi

import "strings"

// shortcutName is the Start menu entry's file name for a program called
// `title`: the name Settings › Apps shows, as a .lnk
// (shortcut_windows.go). A character Windows does not allow in a file
// name is dropped - the helper's title has none, but it is a string
// somebody could change without thinking of this.
func shortcutName(title string) string {
	clean := strings.Map(func(r rune) rune {
		if r < 0x20 || strings.ContainsRune(`\/:*?"<>|`, r) {
			return -1
		}
		return r
	}, title)
	clean = strings.TrimRight(strings.TrimSpace(clean), ". ")
	if clean == "" {
		clean = "OmniChest 3D helper"
	}
	return clean + ".lnk"
}
