//go:build !linux && !darwin

package dialogs

import "github.com/ncruces/zenity"

// namedButtons is Windows': NameButtons is never set there, and a button
// renamed in its message box is clipped, so the names stay the ones it
// draws.
func namedButtons(_, extra, _ string) []zenity.Option {
	if extra != "" {
		return []zenity.Option{zenity.ExtraButton("No")}
	}
	return nil
}
