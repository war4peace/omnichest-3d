// Package plaintext turns a string that came from the server into one
// line of plain text, fit for a menu, a tooltip or a balloon.
//
// Go decodes a JSON "\u0000" without complaint, and a NUL is the one
// character Windows' own string routines cannot take: x/sys's
// StringToUTF16 panics on it, and it did so inside the tray's window
// procedure, where nothing recovers. The account name is saved to
// config.json, so a poisoned one crashed the helper at every start.
// Every name the server sends passes through here before it is shown or
// saved.
package plaintext

import (
	"strings"
	"unicode"
)

// Line replaces every control character and line or paragraph
// separator with a space, and collapses runs of spaces into one.
func Line(s string) string {
	s = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) || unicode.Is(unicode.Zl, r) || unicode.Is(unicode.Zp, r) {
			return ' '
		}
		return r
	}, s)
	return strings.Join(strings.Fields(s), " ")
}
