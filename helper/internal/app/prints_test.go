package app

import (
	"slices"
	"strings"
	"testing"
	"time"

	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/library"
	"omnichest3d/helper/internal/protocol"
)

// The server's print folders: found by the helper itself, as the
// download folder is, and a print's file shown in one.

const (
	testPrints      = "/mnt/nas/software/Prints"
	testPrintsLocal = `\\tower\Software\Prints`
	testPrintsShare = "smb://tower/Software"
	otherPrints     = "/mnt/nas/resin"
	testPrintFile   = testPrintsLocal + `\FDM\Flowers\rose.gcode`
)

func showPrint(id string) protocol.Request {
	return protocol.Request{ID: id, Kind: protocol.KindShowPrint, Print: &protocol.Print{ID: 52, Name: "rose.gcode"},
		LibraryRoot: testPrints, Path: []string{"FDM", "Flowers", "rose.gcode"}}
}

// printing is a server with one print folder and three files to find it by.
func printing(t *testing.T) *fakeServer {
	server := newFakeServer(t)
	server.prints = []protocol.ServerLibrary{{Root: testPrints, Label: "Prints", Share: testPrintsShare}}
	server.printed = map[string][][]string{
		testPrints:  {{"FDM", "a.gcode"}, {"FDM", "b.gcode"}, {"RESIN", "c.ctb"}},
		otherPrints: {{"d.ctb"}, {"e.ctb"}, {"f.ctb"}},
	}
	return server
}

// withPrints is a desktop that has the print folder open.
func withPrints() *fakeDesktop {
	desk := newFakeDesktop()
	desk.foundAt = map[string]*library.Match{testPrints: {Path: testPrintsLocal, Found: 3, Of: 3}}
	desk.dirs = map[string]bool{testPrintsLocal: true}
	desk.files = map[string]bool{testPrintFile: true}
	return desk
}

func (s *fakeServer) askedAbout() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.printsAsked)
}

// TestAPrintFolderIsFoundUnaskedAndAPrintShownInIt: told of the folder,
// the helper looks for it, says once where it is, tells the server it has
// it, and shows a print's file in it, with no dialog. It is kept apart
// from the libraries.
func TestAPrintFolderIsFoundUnaskedAndAPrintShownInIt(t *testing.T) {
	server := printing(t)
	server.send(showPrint("p-1"))
	desk := withPrints()
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	eventually(t, "the print shown", func() bool { _, ok := server.result("p-1"); return ok })
	if result, _ := server.result("p-1"); !result.OK {
		t.Errorf("answered %+v", result)
	}
	if launches, _, folders, shown := desk.recorded(); !slices.Equal(shown, []string{testPrintFile}) || len(launches)+len(folders) != 0 {
		t.Errorf("shown %v, launched %v, opened %v", shown, launches, folders)
	}
	if asked := desk.ask.askedList(); len(asked) != 0 {
		t.Errorf("the helper asked %v", asked)
	}
	if note := `The server's print folder is \\tower\Software\Prints on this computer.`; !desk.tray.noted(note) {
		t.Errorf("not said: %q in %v", note, desk.tray.noteList())
	}
	saved, _ := store.Load()
	if l, ok := saved.PrintsFor(testPrints); !ok || l.Path != testPrintsLocal || l.Label != "Prints" {
		t.Errorf("saved %+v", saved.Prints)
	}
	if len(saved.Libraries) != 1 || saved.Downloads != nil {
		t.Errorf("kept among the others: %+v, %+v", saved.Libraries, saved.Downloads)
	}
	if item := desk.tray.item(t, "Print folder"); item.Label != `Print folder: \\tower\Software\Prints…` {
		t.Errorf("the menu says %q", item.Label)
	}
	state, _ := server.lastState()
	if len(state.Prints) != 1 || *state.Prints[0].Root != testPrints || len(state.Libraries) != 1 || state.Downloads != nil {
		t.Errorf("the wait told the server %+v", state)
	}
}

// TestEachPrintFolderIsLookedForByItself: one found and one not, the
// second is looked for no more at the next waits, and each has a line of
// its own, named by its folder.
func TestEachPrintFolderIsLookedForByItself(t *testing.T) {
	server := printing(t)
	server.prints = append(server.prints, protocol.ServerLibrary{Root: otherPrints, Label: "resin"})
	desk := withPrints()
	desk.foundAt[otherPrints] = nil
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	eventually(t, "both looked for", func() bool { return len(server.askedAbout()) == 2 })
	eventually(t, "two more waits", func() bool {
		server.mu.Lock()
		defer server.mu.Unlock()
		return len(server.states) >= 4
	})
	if asked := server.askedAbout(); !slices.Equal(asked, []string{testPrints, otherPrints}) {
		t.Errorf("looked for %v", asked)
	}
	if note := `The server's print folder Prints is \\tower\Software\Prints on this computer.`; !desk.tray.noted(note) {
		t.Errorf("not said: %q in %v", note, desk.tray.noteList())
	}
	for _, label := range []string{`Print folder for Prints: \\tower\Software\Prints…`, "Print folder for resin: not set…"} {
		if !slices.Contains(labels(desk.tray.items()), label) {
			t.Errorf("no line %q in %q", label, labels(desk.tray.items()))
		}
	}
}

// TestAPrintFolderNotCertainIsLeftToThePerson, as the download folder is.
func TestAPrintFolderNotCertainIsLeftToThePerson(t *testing.T) {
	server := printing(t)
	desk := withPrints()
	desk.foundAt[testPrints] = &library.Match{Path: testPrintsLocal, Found: 2, Of: 3}
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	eventually(t, "looked for", func() bool { return len(server.askedAbout()) == 1 })
	time.Sleep(300 * time.Millisecond)
	if saved, _ := store.Load(); len(saved.Prints) != 0 {
		t.Errorf("taken: %+v", saved.Prints)
	}
	if notes, asked := desk.tray.noteList(), desk.ask.askedList(); len(notes)+len(asked) != 0 {
		t.Errorf("said %v, asked %v", notes, asked)
	}
}

// TestTheMenusPrintFolderFindsItInItsOwnWords: its share closed, the
// menu's line offers to open it, then asks before it uses what it found.
func TestTheMenusPrintFolderFindsItInItsOwnWords(t *testing.T) {
	server := printing(t)
	desk := withPrints()
	desk.foundAt[testPrints] = nil
	desk.opensShares = true
	desk.openShare = func(string) (string, error) {
		desk.mu.Lock()
		defer desk.mu.Unlock()
		desk.foundAt[testPrints] = &library.Match{Path: "/Volumes/Software/Prints", Found: 3, Of: 3}
		return "/Volumes/Software/Prints", nil
	}
	desk.ask.asks = []desktop.Answer{desktop.Yes}
	desk.ask.threeWay = []desktop.Answer{desktop.Yes}
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	eventually(t, "looked for", func() bool { return len(server.askedAbout()) == 1 })
	desk.tray.item(t, "Print folder").Do()
	eventually(t, "the folder kept", func() bool {
		saved, _ := store.Load()
		l, ok := saved.PrintsFor(testPrints)
		return ok && l.Path == "/Volumes/Software/Prints"
	})
	if !slices.Equal(desk.opened(), []string{testPrintsShare}) {
		t.Errorf("shares opened: %v", desk.opened())
	}
	for _, part := range []string{
		"Choose the folder where this computer sees the server's print folder\n\n    " + testPrints + "\n\n" +
			"None of the shares this computer has open holds it. The server says it is on " + testPrintsShare + ".",
		"(3 of 3 print files in it were there.)",
	} {
		if !desk.ask.wasAsked(part) {
			t.Errorf("not asked: %q in %v", part, desk.ask.askedList())
		}
	}
}

// TestAPrintFolderWithNothingInItIsSaidToHaveNothing.
func TestAPrintFolderWithNothingInItIsSaidToHaveNothing(t *testing.T) {
	server := printing(t)
	server.printed = nil
	desk := withPrints()
	desk.foundAt[testPrints] = nil
	desk.opensShares = true
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "looked for", func() bool { return len(server.askedAbout()) == 1 })
	desk.tray.item(t, "Print folder").Do()
	eventually(t, "asked for", func() bool {
		return desk.ask.wasAsked("The server has found no print files in it yet, so the helper cannot look for it.\n\n" +
			"OK opens the folder picker.")
	})
}

// TestAClosedPrintFolderIsOfferedAndThePrintShown: its share closed, the
// helper says so, offers to open it, and then shows the file.
func TestAClosedPrintFolderIsOfferedAndThePrintShown(t *testing.T) {
	server := printing(t)
	server.send(showPrint("p-1"))
	desk := closedShare()
	desk.foundAt = map[string]*library.Match{testPrints: nil}
	desk.shareAddress, desk.shareRoot = testPrintsShare, testPrintsLocal
	desk.dirs = map[string]bool{testPrintsLocal: true}
	desk.files = map[string]bool{testPrintFile: true}
	desk.ask.asks = []desktop.Answer{desktop.Yes}
	store := pairedStore(t, server.URL)
	cfg, _ := store.Load()
	cfg.SetPrints(config.Library{ServerRoot: testPrints, Path: testPrintsLocal})
	if err := store.Save(cfg); err != nil {
		t.Fatal(err)
	}
	start(t, store, desk)

	eventually(t, "the print shown", func() bool { _, _, _, shown := desk.recorded(); return len(shown) == 1 })
	// The answer goes out beside the offer, so it can arrive after the folder opened.
	eventually(t, "p-1 answered", func() bool { _, ok := server.result("p-1"); return ok })
	if result, _ := server.result("p-1"); result.OK || result.Error != protocol.ErrShareClosed {
		t.Errorf("answered %+v", result)
	}
	if !desk.ask.wasAsked("rose.gcode's folder could not be opened: the share it is on, " + testPrintsShare) {
		t.Errorf("the offer reads %v", desk.ask.askedList())
	}
}

// TestNothingIsSaidOfPrintFoldersByAnOlderServer: no search, no line,
// nothing in the wait.
func TestNothingIsSaidOfPrintFoldersByAnOlderServer(t *testing.T) {
	server := newFakeServer(t)
	desk := withPrints()
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "a wait answered", func() bool { return waitedOnce(server) })
	if asked := server.askedAbout(); len(asked) != 0 {
		t.Errorf("looked for %v", asked)
	}
	for _, label := range labels(desk.tray.items()) {
		if strings.HasPrefix(label, "Print folder") {
			t.Errorf("the menu has %q", label)
		}
	}
	if state, _ := server.lastState(); state.Prints != nil {
		t.Errorf("the wait told the server %+v", state)
	}
}

// TestALibraryThatWasAPrintFolderIsALibrary: added as one since, its
// folder is found and kept as a library's is.
func TestALibraryThatWasAPrintFolderIsALibrary(t *testing.T) {
	store := pairedStore(t, "http://192.0.2.1:9791")
	cfg, _ := store.Load()
	cfg.SetPrints(config.Library{ServerRoot: testPrints, Path: testPrintsLocal})
	a := &App{store: store, cfg: cfg}
	if kind := a.kindOf(testPrints); kind != aPrintFolder {
		t.Errorf("before the server has said: %v", kind)
	}
	a.server = []protocol.ServerLibrary{{Root: testPrints, Label: "Prints"}}
	if kind := a.kindOf(testPrints); kind != aLibrary {
		t.Errorf("named as a library: %v", kind)
	}
	a.prints = a.server
	if kind := a.kindOf(testPrints); kind != aPrintFolder {
		t.Errorf("named as a print folder: %v", kind)
	}
}
