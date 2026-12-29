package winapi

import (
	"strings"
	"testing"
	unicodeutf16 "unicode/utf16"
)

func decode(buffer []uint16) string {
	for i, unit := range buffer {
		if unit == 0 {
			return string(unicodeutf16.Decode(buffer[:i]))
		}
	}
	return string(unicodeutf16.Decode(buffer))
}

// The panic this replaces killed the helper from inside the tray's
// window procedure, and through a saved account name, at every start.
func TestCopyUTF16TakesANulWithoutPanicking(t *testing.T) {
	buffer := make([]uint16, 128)
	copyUTF16(buffer, "eve\x00x checked this computer")
	if got := decode(buffer); got != "eve x checked this computer" {
		t.Errorf("%q", got)
	}
}

func TestCopyUTF16CutsALongStringAndStillEndsInZero(t *testing.T) {
	buffer := make([]uint16, 128)
	copyUTF16(buffer, strings.Repeat("a", 300))
	if buffer[127] != 0 {
		t.Error("the buffer must end in its closing zero")
	}
	if got := decode(buffer); got != strings.Repeat("a", 127) {
		t.Errorf("%d characters kept", len(got))
	}
}

func TestCopyUTF16NeverEndsOnHalfASurrogatePair(t *testing.T) {
	buffer := make([]uint16, 8)
	// Six letters then a dragon, which is two UTF-16 units: the cut at
	// seven units would fall between them.
	copyUTF16(buffer, "abcdef🐉")
	if got := decode(buffer); got != "abcdef" {
		t.Errorf("%q", got)
	}
	copyUTF16(buffer, "abcde🐉")
	if got := decode(buffer); got != "abcde🐉" {
		t.Errorf("a pair that fits is kept: %q", got)
	}
}

func TestCopyUTF16FitsExactly(t *testing.T) {
	buffer := make([]uint16, 4)
	copyUTF16(buffer, "abc")
	if got := decode(buffer); got != "abc" || buffer[3] != 0 {
		t.Errorf("%q %v", got, buffer)
	}
}

func TestMenuLabel(t *testing.T) {
	for _, c := range []struct{ in, want string }{
		{"Tools & Toys", "Tools && Toys"},
		{"a\x00b", "a b"},
		{"name\twith tab", "name with tab"},
	} {
		if got := menuLabel(c.in); got != c.want {
			t.Errorf("menuLabel(%q) = %q, want %q", c.in, got, c.want)
		}
	}
}

func TestBaseName(t *testing.T) {
	// Moved here from single_windows.go, where nothing on this server
	// could run it. It reads a path Windows handed back, so both
	// separators have to work.
	cases := map[string]string{
		`C:\Program Files\OmniChest 3D Helper\OmniChest3D-Helper.exe`: "OmniChest3D-Helper.exe",
		`\\tower\stl_lib\Pack\model.stl`:                              "model.stl",
		"C:/Program Files/x/y.exe":                                    "y.exe",
		"OmniChest3D-Helper.exe":                                      "OmniChest3D-Helper.exe",
		"":                                                            "",
		`C:\ends\with\a\`:                                             "",
	}
	for path, want := range cases {
		if got := baseName(path); got != want {
			t.Errorf("baseName(%q) = %q, want %q", path, got, want)
		}
	}
}

func TestSplitUTF16List(t *testing.T) {
	// The multi-string shape several Windows APIs answer in: a run of
	// NUL-terminated strings ending in an empty one. Getting it wrong is
	// how a list of package families or mapped drives comes back one
	// element short.
	buffer := []uint16{'a', 'b', 0, 'c', 0, 0}
	if got := splitUTF16List(buffer); len(got) != 2 || got[0] != "ab" || got[1] != "c" {
		t.Fatalf("%q", got)
	}
	if got := splitUTF16List([]uint16{0}); len(got) != 0 {
		t.Errorf("an empty list is empty, not [\"\"]: %q", got)
	}
	// Runs of NULs are skipped rather than yielding empty strings.
	if got := splitUTF16List([]uint16{'x', 0, 0, 'y', 0, 0}); len(got) != 2 || got[1] != "y" {
		t.Fatalf("%q", got)
	}
	// Non-ASCII survives the round trip: a package family name can hold
	// anything a file name can.
	wide := encodeUTF16("Ärger – 郁金香")
	if got := splitUTF16List(append(wide, 0)); len(got) != 1 || got[0] != "Ärger – 郁金香" {
		t.Fatalf("%q", got)
	}
}

func TestOpenableURL(t *testing.T) {
	// The check that sits next to a printer's emergency stop: nothing but
	// a web address is ever handed to the shell.
	for _, raw := range []string{"http://192.0.2.74/", "https://example.invalid/computers", "HTTP://x/"} {
		if !OpenableURL(raw) {
			t.Errorf("%q should be openable", raw)
		}
	}
	for _, raw := range []string{
		"file:///C:/Windows/System32/calc.exe",
		`C:\Windows\System32\calc.exe`,
		"javascript:alert(1)",
		"ftp://tower/x",
		"",
		"\x00http://x/",
	} {
		if OpenableURL(raw) {
			t.Errorf("%q must not be openable", raw)
		}
	}
}

// TestATooltipKeepsItsLinesApart: the tooltip is the connection line,
// then a line a task the server runs, and copyUTF16 must not make the
// line feed between them a space, or Windows shows one line run
// together.
func TestATooltipKeepsItsLinesApart(t *testing.T) {
	buffer := make([]uint16, 128)
	copyLines(buffer, "OmniChest 3D helper: Connected as editor\nJunk · Models 40%\r\x00\t")
	if got := decode(buffer); got != "OmniChest 3D helper: Connected as editor\nJunk · Models 40%   " {
		t.Errorf("%q", got)
	}
	// Everywhere else a line feed is still a space.
	copyUTF16(buffer, "a\nb")
	if got := decode(buffer); got != "a b" {
		t.Errorf("%q", got)
	}
	// And a tooltip is cut as any text is, ending in its closing zero.
	copyLines(buffer, strings.Repeat("a\n", 100))
	if buffer[127] != 0 || len(decode(buffer)) != 127 {
		t.Errorf("%d kept", len(decode(buffer)))
	}
}
