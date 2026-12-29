package winpath

import "testing"

func TestCheckSegmentRefusesEverythingThatCouldLeaveTheFolder(t *testing.T) {
	refused := []string{
		"", ".", "..", "...", " ", ". .",
		`a\b`, "a/b", "file.stl:stream", "C:", "a\x00b", "a\nb", "a\x7fb",
		"name.", "name ", "CON", "con.stl", "Nul.txt", "COM1", "lpt9.3mf", "COM¹", "CONIN$", "AUX .stl",
	}
	for _, s := range refused {
		p := CheckSegment(s)
		if p == nil {
			t.Errorf("%q was accepted", s)
			continue
		}
		if p.NotFound {
			t.Errorf("%q should be a fault, not a missing file: %s", s, p.Reason)
		}
	}
}

func TestCheckSegmentReportsUnstorableNamesAsMissing(t *testing.T) {
	for _, s := range []string{"what?.stl", "a*b", `say "hi"`, "a<b", "a>b", "a|b"} {
		p := CheckSegment(s)
		if p == nil || !p.NotFound {
			t.Errorf("%q: got %+v, want a not-found problem", s, p)
		}
	}
}

func TestCheckSegmentAcceptsRealLibraryNames(t *testing.T) {
	for _, s := range []string{
		"Base 2.stl", "obj_11_Écoulements.stl", "SV3D – Dario Valer Return of Jade Sculpture",
		"CH-07_Badger_Body.stl", "キャラクター.stl", ".hidden", "CONSOLE.stl", "COM10", "a..b", "-rf.stl",
	} {
		if p := CheckSegment(s); p != nil {
			t.Errorf("%q refused: %s", s, p.Reason)
		}
	}
}

func TestClean(t *testing.T) {
	cases := map[string]string{
		`C:`:                     `C:\`,
		`C:\`:                    `C:\`,
		`C:\Models\`:             `C:\Models`,
		`V:/3DPrinting//Models/`: `V:\3DPrinting\Models`,
		`\\tower\stl_lib\`:       `\\tower\stl_lib`,
		`\Windows\System32`:      `\Windows\System32`,
		"/mnt/nas/stl_lib/":      `\mnt\nas\stl_lib`,
		`\\tower\\stl_lib\\x`:    `\\tower\stl_lib\x`,
	}
	for in, want := range cases {
		if got := Clean(in); got != want {
			t.Errorf("Clean(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestJoin(t *testing.T) {
	if got := Join(`V:\`, "3DPrinting", "Models"); got != `V:\3DPrinting\Models` {
		t.Error(got)
	}
	if got := Join(`\\tower\stl_lib`, "_UNSORTED", "Base 2.stl"); got != `\\tower\stl_lib\_UNSORTED\Base 2.stl` {
		t.Error(got)
	}
}

func TestBaseDirExt(t *testing.T) {
	if Base(`C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe`) != "prusa-slicer.exe" {
		t.Error("base")
	}
	if Dir(`C:\Program Files\x.exe`) != `C:\Program Files` || Dir(`C:\x.exe`) != `C:\` {
		t.Error("dir")
	}
	if Ext("Rear Panel.3MF") != "3mf" || Ext("noext") != "" || Ext(`a.b\c`) != "" {
		t.Error("ext")
	}
}

func TestARootedPathKeepsItsFirstSeparator(t *testing.T) {
	// The server's own library root is compared and joined with the
	// same code (the live check builds paths under /mnt/nas/stl_lib),
	// and \\Windows means something of its own on Windows.
	if got := Join("/mnt/nas/stl_lib", "Anime", "Base 2.stl"); got != `\mnt\nas\stl_lib\Anime\Base 2.stl` {
		t.Error(got)
	}
	if !Under("/mnt/nas/stl_lib/Anime/Base 2.stl", "/mnt/nas/stl_lib") {
		t.Error("a file under the root is under the root")
	}
	if Under("/mnt/nas/stl_lib2/x", "/mnt/nas/stl_lib") {
		t.Error("a sibling is not")
	}
}

func TestUnderComparesWithoutCaseAndOnlyAtASeparator(t *testing.T) {
	root := `\\tower\Library`
	if !Under(`\\TOWER\library\a\b.stl`, root) {
		t.Error("case should not matter")
	}
	if Under(`\\tower\Library2\b.stl`, root) {
		t.Error("a sibling with a longer name is not inside")
	}
	if Under(root, root) || Under(`\\tower\Library\`, root) {
		t.Error("the root itself is not inside")
	}
	if !Under(`V:\x`, `V:\`) {
		t.Error("a drive root has children")
	}
}

func TestSplitUNC(t *testing.T) {
	host, share, rest, ok := SplitUNC(`\\tower\software\3DPrinting\Models`)
	if !ok || host != "tower" || share != "software" || rest != `3DPrinting\Models` {
		t.Error(host, share, rest, ok)
	}
	if _, _, _, ok := SplitUNC(`C:\x`); ok {
		t.Error("a drive path is not UNC")
	}
	if _, _, _, ok := SplitUNC(`\\?\C:\x`); ok {
		t.Error("a device path is not UNC")
	}
}

func TestANSIMatches(t *testing.T) {
	// The question is not "is this character dangerous" but "did the
	// conversion invent a quote or a separator" - because the best-fit
	// tables differ per code page (`¥` and `₩` become `\` on cp932 and
	// cp949), so a character list would be wrong somewhere.
	cases := []struct {
		name      string
		original  string
		converted string
		want      bool
	}{
		{"unchanged", `\\tower\lib\Pack\a.stl`, `\\tower\lib\Pack\a.stl`, true},
		{"a quote appeared", `\\tower\lib\a＂ --load x ＂b.stl`, `\\tower\lib\a" --load x "b.stl`, false},
		{"a separator appeared", `\\tower\lib\a＼b.stl`, `\\tower\lib\a\b.stl`, false},
		{"a separator vanished", `\\tower\lib\a.stl`, `\\towerlib\a.stl`, false},
		{"ordinary non-ASCII flattened", `\\tower\lib\Drache – groß.stl`, `\\tower\lib\Drache - gross.stl`, true},
		{"a question mark, which is not quoting", `\\tower\lib\郁金香.stl`, `\\tower\lib\???.stl`, true},
	}
	for _, c := range cases {
		if got := ANSIMatches(c.original, c.converted); got != c.want {
			t.Errorf("%s: ANSIMatches(%q, %q) = %v", c.name, c.original, c.converted, got)
		}
	}
}
