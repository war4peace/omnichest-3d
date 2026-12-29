package share

import (
	"strings"
	"testing"
)

func TestEachSpellingIsOneAddress(t *testing.T) {
	for _, text := range []string{
		"smb://tower/Software", "SMB://tower/Software", "//tower/Software", `\\tower\Software`,
		"smb://tower/Software/", `\\tower\Software\`, " smb://tower/Software ",
		// kio-fuse's folder names the user; the desktop's sign-in says who.
		"smb://editor@tower/Software",
	} {
		got, ok := Parse(text)
		if !ok || got != (Address{Server: "tower", Name: "Software"}) {
			t.Errorf("Parse(%q) = %+v, %v", text, got, ok)
		}
	}
}

func TestAnythingElseIsNoAddress(t *testing.T) {
	for _, text := range []string{
		"", "tower/Software", "https://tower/Software", "smb://tower", "smb://tower/", "smb:///Software",
		"smb://tower/Software/3DPrinting", "smb://tower:445/Software", "smb://tower/Soft\nware", "smb://tower//",
	} {
		if got, ok := Parse(text); ok {
			t.Errorf("Parse(%q) = %+v, want no address", text, got)
		}
	}
}

func TestAnAddressIsWrittenForEachPlatform(t *testing.T) {
	a := Address{Server: "tower", Name: "3D Prints"}
	if a.URL() != "smb://tower/3D Prints" || a.UNC() != `\\tower\3D Prints` {
		t.Errorf("URL %q, UNC %q", a.URL(), a.UNC())
	}
	if (Address{}).URL() != "" || (Address{}).UNC() != "" || !(Address{}).IsZero() {
		t.Error("no address is written as nothing")
	}
}

func TestOneShareWhateverTheCase(t *testing.T) {
	a := Address{Server: "tower", Name: "Software"}
	if !a.Is(Address{Server: "TOWER", Name: "software"}) {
		t.Error("gvfs's lower case is the same share")
	}
	if a.Is(Address{Server: "tower", Name: "Media"}) || a.Is(Address{Server: "nas", Name: "Software"}) {
		t.Error("another share or server is another share")
	}
	if (Address{}).Is(Address{}) {
		t.Error("no address is no share")
	}
}

// What the server's share_address.parse refuses, FromServer refuses too;
// what it keeps, FromServer reads as Parse does.
func TestFromServerRefusesWhatTheServerRefuses(t *testing.T) {
	for _, text := range []string{
		"smb://evil host/sh are", "smb://tower /x", "smb://to?wer/x", "smb://to#wer/x", "smb://to%41wer/x",
		"smb://tower_nas/x", "smb://-tower/x", "smb://tower-/x", "smb://tоwer/x", "smb://user@tower/Software",
		"smb://@tower/Software", "smb://" + strings.Repeat("a", 254) + "/x",
		"smb://tower/" + strings.Repeat("s", 81), "smb://tower/a*b", "smb://tower/a?b", `smb://tower/a"b`,
		"smb://tower/a<b", "smb://tower/a>b", "smb://tower/a|b", "smb://tower/a:b",
	} {
		if got, ok := FromServer(text); ok {
			t.Errorf("FromServer(%q) = %+v, want no address", text, got)
		}
	}
	for _, text := range []string{
		"smb://tower/Software", "SMB://Tower/Software/", "//tower/Software", `\\tower\Software`,
		"smb://192.0.2.10/Software", "smb://tower.home/3D Prints", "smb://t/x",
		"smb://" + strings.Repeat("a", 253) + "/x", "smb://tower/" + strings.Repeat("s", 80),
		"smb://tower/Share#frag", "smb://tower/a%20b", "smb://tower/IPC$",
	} {
		want, _ := Parse(text)
		if got, ok := FromServer(text); !ok || got != want {
			t.Errorf("FromServer(%q) = %+v, %v; Parse gives %+v", text, got, ok, want)
		}
	}
}

// A desktop's own records keep their spellings: a Mac's Bonjour name and
// a kio-fuse folder that names its user are still read by Parse.
func TestParseStillReadsADesktopsOwnRecords(t *testing.T) {
	for _, text := range []string{"smb://Tower._smb._tcp.local/Models", "smb://editor@tower/Software", "smb://MY_NAS/x"} {
		if _, ok := Parse(text); !ok {
			t.Errorf("Parse(%q) refused", text)
		}
	}
}
