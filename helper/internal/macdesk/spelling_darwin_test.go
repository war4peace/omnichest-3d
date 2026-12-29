//go:build darwin

package macdesk

import (
	"bufio"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// TestNamesAreSpelledAsTheMacsSMBClientListsThem: the spellings the test
// Mac's SMB client listed files made on the server under (spelling.go).
func TestNamesAreSpelledAsTheMacsSMBClientListsThem(t *testing.T) {
	for _, c := range []struct{ stored, listed string }{
		{"Braço_Direito.stl", "Braço_Direito.stl"},
		{"Partie latérale/Corniche (1).stl", "Partie latérale/Corniche (1).stl"},
		{"Braço2.txt", "Braço2.txt"},
		{"가.txt", "가.txt"},
		{"Ωmega.txt", "Ωmega.txt"},
		{"a≠b.txt", "a≠b.txt"},
		{"Å.txt", "Å.txt"},
		{"豈.txt", "豈.txt"},
		{"xá̧.txt", "xá̧.txt"},
		{"\U0001F600.txt", "\U0001F600.txt"},
		{"Torre Marin – Google Drive", "Torre Marin – Google Drive"},
		{"plain/LUNA 2-2 FIX.stl", "plain/LUNA 2-2 FIX.stl"},
		{"not \xff UTF-8 é", "not \xff UTF-8 é"},
	} {
		if got := decompose(c.stored); got != c.listed {
			t.Errorf("decompose(%+q) = %+q, want %+q", c.stored, got, c.listed)
		}
		if got := decompose(c.listed); got != c.listed {
			t.Errorf("spelled twice, %+q became %+q", c.listed, got)
		}
	}
}

// TestEveryListedModelIsFoundByItsMacSpelling checks, by hand, a list of
// model paths as the server stores them - one a line, under the folder
// HELPER_MAC_LIBRARY - by the spelling the helper looks them up by (every
// accented model path in one library). Skipped unless both are set.
func TestEveryListedModelIsFoundByItsMacSpelling(t *testing.T) {
	list, root := os.Getenv("HELPER_MAC_PATHS"), os.Getenv("HELPER_MAC_LIBRARY")
	if list == "" || root == "" {
		t.Skip("HELPER_MAC_PATHS and HELPER_MAC_LIBRARY name the list and the library's folder")
	}
	file, err := os.Open(list)
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	lines := bufio.NewScanner(file)
	lines.Buffer(make([]byte, 64<<10), 1<<20)
	var checked, missing int
	for lines.Scan() {
		rel := lines.Text()
		if rel == "" {
			continue
		}
		checked++
		path := paths{}.Join(root, strings.Split(rel, "/")...)
		if ok, _ := (files{}).IsRegularFile(path); !ok {
			missing++
			if missing <= 50 {
				t.Errorf("not found: %+q (looked for %+q)", rel, filepath.Base(path))
			}
		}
	}
	if err := lines.Err(); err != nil {
		t.Fatal(err)
	}
	t.Logf("%d of %d found", checked-missing, checked)
}
