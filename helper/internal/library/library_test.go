package library

import (
	"context"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// oneMappedDrive is a machine with V: mapped to the share that holds
// the first library, and no drive for the second, which is reached as
// \\tower\stl_lib.
var oneMappedDrive = []Drive{{Letter: "V:", UNC: `\\tower\software`}}

type fakeEnv struct {
	drives []Drive
	dirs   map[string]bool // lower-case path -> exists
	slow   map[string]bool // paths that hang until the context is done
	probes atomic.Int64
}

func (f *fakeEnv) Drives() []Drive { return f.drives }

func (f *fakeEnv) Exists(ctx context.Context, path string) bool {
	f.probes.Add(1)
	key := strings.ToLower(path)
	if f.slow[key] {
		<-ctx.Done()
		return false
	}
	return f.dirs[key]
}

func samples() [][]string {
	return [][]string{
		{"Anime", "Kanohira"},
		{"Vehicles", "1970 Chancellor RT"},
		{"_UNSORTED", "Desktop Arcade Volleyball"},
	}
}

func TestCandidatesTryTheDeepestTailFirst(t *testing.T) {
	got := Candidates("/mnt/nas/shared/3DPrinting/Models", oneMappedDrive)
	want := []string{
		`V:\mnt\nas\shared\3DPrinting\Models`,
		`V:\nas\shared\3DPrinting\Models`,
		`V:\shared\3DPrinting\Models`,
		`V:\3DPrinting\Models`,
		`V:\Models`,
		`V:\`,
	}
	for i, path := range want {
		if i >= len(got) || got[i] != path {
			t.Fatalf("candidate %d is %q, want %q (%q)", i, got[min(i, len(got)-1)], path, got)
		}
	}
	joined := strings.Join(got, "\n")
	if !strings.Contains(joined, `\\tower\software\3DPrinting\Models`) {
		t.Error("the share behind the drive is tried too")
	}
	if !strings.Contains(joined, `\\tower\shared\3DPrinting\Models`) {
		t.Error("a share named after one of the server's folders is tried")
	}
}

func TestSearchFindsTheLiveLibraryBehindADriveLetter(t *testing.T) {
	env := &fakeEnv{drives: oneMappedDrive, dirs: map[string]bool{
		`v:\3dprinting\models\anime\kanohira`:                      true,
		`v:\3dprinting\models\vehicles\1970 chancellor rt`:         true,
		`v:\3dprinting\models\_unsorted\desktop arcade volleyball`: true,
	}}
	match := Search(context.Background(), env, "/mnt/nas/shared/3DPrinting/Models", samples())
	if match == nil {
		t.Fatal("not found")
	}
	if match.Path != `V:\3DPrinting\Models` || match.Found != 3 || match.Of != 3 {
		t.Fatalf("%+v", match)
	}
	if match.UNC != `\\tower\software\3DPrinting\Models` {
		t.Errorf("the share form is what opening uses, got %q", match.UNC)
	}
	if match.Local() != match.UNC {
		t.Error("Local should prefer the share form")
	}
}

func TestSearchFindsAShareNamedAfterTheServersFolder(t *testing.T) {
	env := &fakeEnv{drives: oneMappedDrive, dirs: map[string]bool{
		`\\tower\stl_lib\anime\kanohira`:                      true,
		`\\tower\stl_lib\vehicles\1970 chancellor rt`:         true,
		`\\tower\stl_lib\_unsorted\desktop arcade volleyball`: true,
	}}
	match := Search(context.Background(), env, "/mnt/nas/stl_lib", samples())
	if match == nil || match.Path != `\\tower\stl_lib` || match.Found != 3 {
		t.Fatalf("%+v", match)
	}
	if match.UNC != "" {
		t.Error("a share path has no drive letter to turn into one")
	}
}

// TestSearchTriesTheSharesAddressAfterTheDrives: a computer with no drive
// mapped to the library's share finds it at the address the server names,
// \\tower\Software, which Windows opens with the user's own sign-in; the
// mapped drives come first.
func TestSearchTriesTheSharesAddressAfterTheDrives(t *testing.T) {
	env := &fakeEnv{dirs: map[string]bool{
		`\\tower\software\3dprinting\models\anime\kanohira`:                      true,
		`\\tower\software\3dprinting\models\vehicles\1970 chancellor rt`:         true,
		`\\tower\software\3dprinting\models\_unsorted\desktop arcade volleyball`: true,
	}}
	root := "/mnt/nas/shared/3DPrinting/Models"
	if match := Search(context.Background(), env, root, samples()); match != nil {
		t.Fatalf("found with no drive and no address: %+v", match)
	}
	match := Search(context.Background(), env, root, samples(), `\\tower\Software`)
	if match == nil || match.Path != `\\tower\Software\3DPrinting\Models` || match.Found != 3 {
		t.Fatalf("%+v", match)
	}
	// The drives come first; the address, the same share as the drive's
	// in another case, is not tried twice.
	got := Candidates(root, oneMappedDrive, `\\tower\Software`)
	at := func(path string) int {
		return slices.IndexFunc(got, func(c string) bool { return strings.EqualFold(c, path) })
	}
	drive, address := at(`V:\3DPrinting\Models`), at(`\\tower\Software\3DPrinting\Models`)
	if drive < 0 || address < 0 || drive > address || len(got) != len(Candidates(root, oneMappedDrive)) {
		t.Errorf("the drives come first, and one share is tried once: %q", got)
	}
	other := Candidates(root, oneMappedDrive, `\\nas\Media`)
	if at := slices.Index(other, `\\nas\Media\3DPrinting\Models`); at < 0 || at < slices.Index(other, `V:\Models`) {
		t.Errorf("another share is tried after the drives: %q", other)
	}
	if got := Candidates(root, nil, "not an address"); len(got) != 0 {
		t.Errorf("a share that is no address is not tried: %q", got)
	}
}

func TestSearchPrefersTheFolderWithMostSamples(t *testing.T) {
	env := &fakeEnv{drives: []Drive{{Letter: "V:", UNC: `\\tower\software`}, {Letter: "W:", UNC: `\\tower\old`}},
		dirs: map[string]bool{
			// An old copy with one folder in common.
			`w:\3dprinting\models\anime\kanohira`: true,
			// The real one.
			`v:\3dprinting\models\anime\kanohira`:                      true,
			`v:\3dprinting\models\vehicles\1970 chancellor rt`:         true,
			`v:\3dprinting\models\_unsorted\desktop arcade volleyball`: true,
		}}
	match := Search(context.Background(), env, "/mnt/nas/shared/3DPrinting/Models", samples())
	if match == nil || match.Path != `V:\3DPrinting\Models` || match.Found != 3 {
		t.Fatalf("%+v", match)
	}
}

func TestSearchFindsNothingWhenTheLibraryIsNotThere(t *testing.T) {
	env := &fakeEnv{drives: oneMappedDrive, dirs: map[string]bool{`v:\something\else`: true}}
	if match := Search(context.Background(), env, "/mnt/nas/stl_lib", samples()); match != nil {
		t.Fatalf("%+v", match)
	}
	if env.probes.Load() == 0 {
		t.Error("it should at least have looked")
	}
}

func TestADeadShareDoesNotHoldUpTheSearch(t *testing.T) {
	env := &fakeEnv{
		drives: []Drive{{Letter: "X:", UNC: `\\gone\share`}, {Letter: "V:", UNC: `\\tower\software`}},
		dirs: map[string]bool{
			`v:\3dprinting\models\anime\kanohira`:                      true,
			`v:\3dprinting\models\vehicles\1970 chancellor rt`:         true,
			`v:\3dprinting\models\_unsorted\desktop arcade volleyball`: true,
		},
		slow: map[string]bool{},
	}
	for _, candidate := range Candidates("/mnt/nas/shared/3DPrinting/Models", env.drives) {
		if strings.HasPrefix(strings.ToLower(candidate), "x:") || strings.Contains(candidate, "gone") {
			env.slow[strings.ToLower(candidate+`\Anime\Kanohira`)] = true
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	done := make(chan *Match, 1)
	go func() { done <- Search(ctx, env, "/mnt/nas/shared/3DPrinting/Models", samples()) }()
	select {
	case match := <-done:
		if match == nil || match.Path != `V:\3DPrinting\Models` {
			t.Fatalf("%+v", match)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the search waited for the dead share")
	}
}

func TestCheckCountsWhatIsThere(t *testing.T) {
	env := &fakeEnv{drives: oneMappedDrive, dirs: map[string]bool{`v:\lib\anime\kanohira`: true}}
	match := Check(context.Background(), env, `V:\lib\`, samples())
	if match.Found != 1 || match.Of != 3 || match.Path != `V:\lib` {
		t.Fatalf("%+v", match)
	}
}

func TestUNCFor(t *testing.T) {
	if got := UNCFor(`V:\3DPrinting\Models`, oneMappedDrive); got != `\\tower\software\3DPrinting\Models` {
		t.Error(got)
	}
	if got := UNCFor(`C:\Models`, oneMappedDrive); got != "" {
		t.Error(got)
	}
	if got := UNCFor(`v:\`, oneMappedDrive); got != `\\tower\software` {
		t.Error(got)
	}
}

func min(a, b int) int {
	if a < b {
		return a
	}
	return b
}
