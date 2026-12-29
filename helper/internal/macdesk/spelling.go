package macdesk

import (
	"strings"
	"unicode/utf8"
)

// How a Mac spells a name on a share: macOS's SMB client lists every name
// with its accented letters taken apart - ç as c and a cedilla mark -
// whatever the server stores, and once it has listed a folder, as Finder does
// when someone looks in it, finds a file there only by that spelling.
// Measured on the test Mac:
//
//   - Every model path of one library that is not plain ASCII, 13,146 of
//     them: all found by the helper's spelling, before and after their
//     folders were listed. By the server's own spelling, all before, and
//     1,090 not found after.
//   - Files made on the server for it: ç stored composed or decomposed,
//     a Hangul syllable, an emoji, each found by macOS's own spelling of
//     it (CoreFoundation's file system representation).
//   - Ω (the ohm sign), ≠, Å (the ångström sign), 豈: macOS leaves each as
//     it is, where Unicode's decomposition (NFD) changes it, and only
//     macOS's spelling found them.
//   - Two accent marks stored out of Unicode's order: listed in the order
//     stored, and not found once reordered, as macOS's spelling of the
//     whole name does. So each character is spelled on its own, and what
//     follows it is never moved.
//   - A name holding : ? * | " < > or \, or ending in a space or a dot, is
//     listed as a short made-up name (BAYTAM~F.TXT) - the server's doing,
//     which Windows sees too - and cannot be found by its own. No model path
//     in one library holds one.

// decompose spells `s` as a Mac's SMB client lists it: each character
// that is not ASCII as macOS spells it in a file's name (spell), the
// rest as it is. Bytes that are not UTF-8 are left alone. Spelling a
// name twice gives the same name.
func decompose(s string) string {
	ascii := true
	for i := 0; i < len(s); i++ {
		if s[i] >= utf8.RuneSelf {
			ascii = false
			break
		}
	}
	if ascii {
		return s
	}
	var b strings.Builder
	b.Grow(len(s) + 8)
	for i := 0; i < len(s); {
		r, size := utf8.DecodeRuneInString(s[i:])
		switch {
		case r < utf8.RuneSelf, r == utf8.RuneError && size == 1:
			b.WriteByte(s[i])
		default:
			b.WriteString(spell(r))
		}
		i += size
	}
	return b.String()
}
