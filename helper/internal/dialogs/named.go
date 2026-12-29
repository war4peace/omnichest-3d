//go:build linux || darwin

package dialogs

import "github.com/ncruces/zenity"

// namedButtons are Ask's buttons with their own names. The zenity program
// on Linux and a Mac's alerts size a button around whatever it is called,
// which Windows' message box does not, so only they name them, and only
// this file may (guard's TestDialogButtonsKeepTheirWindowsNames).
func namedButtons(ok, extra, cancel string) []zenity.Option {
	options := []zenity.Option{zenity.OKLabel(ok), zenity.CancelLabel(cancel)}
	if extra != "" {
		options = append(options, zenity.ExtraButton(extra))
	}
	return options
}
