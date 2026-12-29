package winapi

// The text half of this package: no Windows calls, so it builds and is
// tested on the Linux server with everything else.

import (
	"net/url"
	"strings"
	"unicode"
	unicodeutf16 "unicode/utf16"
)

// encodeUTF16 is the string as Windows wants it, with every control
// character - a NUL above all - replaced by a space first. x/sys's
// StringToUTF16, which this replaces, panics on a NUL, and it ran inside
// the tray's window procedure, where a panic ends the program.
func encodeUTF16(s string) []uint16 {
	return encodeKeeping(s, false)
}

// encodeKeeping is encodeUTF16, keeping each line feed when `lines` is
// set: the one control character the tray's tooltip is written with.
func encodeKeeping(s string, lines bool) []uint16 {
	runes := []rune(s)
	for i, r := range runes {
		if unicode.IsControl(r) && !(lines && r == '\n') {
			runes[i] = ' '
		}
	}
	return unicodeutf16.Encode(runes)
}

// copyUTF16 fills a fixed buffer, cutting at a whole character and
// leaving room for the closing zero.
func copyUTF16(dst []uint16, s string) {
	fill(dst, encodeUTF16(s))
}

// copyLines is copyUTF16 for a tooltip of several lines: a line feed
// stays one, where copyUTF16 makes it a space. The tooltip's lines - the
// connection, then a line a task the server runs
// - ran together into one until this kept them apart.
func copyLines(dst []uint16, s string) {
	fill(dst, encodeKeeping(s, true))
}

func fill(dst []uint16, encoded []uint16) {
	if len(dst) == 0 {
		return
	}
	encoded = append(encoded, 0)
	if len(encoded) > len(dst) {
		encoded = encoded[:len(dst)-1]
		// Never end on the first half of a surrogate pair.
		if n := len(encoded); n > 0 && encoded[n-1] >= 0xD800 && encoded[n-1] <= 0xDBFF {
			encoded = encoded[:n-1]
		}
		encoded = append(encoded, 0)
	}
	copy(dst, encoded)
}

// menuLabel doubles any ampersand: Windows would otherwise turn it into
// a keyboard shortcut and hide it, and slicer and folder names contain
// them ("Tools & Toys"). A control character becomes a space - a tab
// would start the menu's shortcut column, and a NUL would end the label.
func menuLabel(label string) string {
	out := make([]rune, 0, len(label))
	for _, r := range label {
		switch {
		case r == '&':
			out = append(out, '&', '&')
		case unicode.IsControl(r):
			out = append(out, ' ')
		default:
			out = append(out, r)
		}
	}
	return string(out)
}

// baseName is the last element of a Windows path, split on either
// separator. It is string handling, and string handling belongs where
// it can be tested.
func baseName(path string) string {
	if i := strings.LastIndexAny(path, `\/`); i >= 0 {
		return path[i+1:]
	}
	return path
}

// splitUTF16List is the multi-string Windows shape - a run of
// NUL-terminated strings, ending in an empty one - as a slice. Several
// APIs answer in it (package family names, mapped drives), and getting
// it wrong is how a list comes back one element short.
func splitUTF16List(buffer []uint16) []string {
	var out []string
	start := 0
	for i, c := range buffer {
		if c != 0 {
			continue
		}
		if i > start {
			out = append(out, decodeUTF16(buffer[start:i]))
		}
		start = i + 1
	}
	return out
}

// decodeUTF16 is the other direction, for a buffer Windows filled. It
// is unicode/utf16's own decoder: the x/sys equivalent stops at the
// first NUL, and the caller here has already split on those.
func decodeUTF16(buffer []uint16) string {
	return string(unicodeutf16.Decode(buffer))
}

// OpenableURL is the rule OpenURL enforces: only http and https, and
// only something that parses as a URL at all.
//
// Here rather than beside the ShellExecute call: this is the check that
// sits next to a printer's emergency stop - printers.WebPage decides
// which address may be opened, and this decides that nothing but a web
// address is ever handed to the shell - and a rule of that kind should
// be tested, not merely read.
func OpenableURL(raw string) bool {
	parsed, err := url.Parse(raw)
	if err != nil {
		return false
	}
	return parsed.Scheme == "http" || parsed.Scheme == "https"
}
