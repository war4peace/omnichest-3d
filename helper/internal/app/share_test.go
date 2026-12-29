package app

import (
	"errors"
	"slices"
	"strings"
	"testing"
	"time"

	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/library"
	"omnichest3d/helper/internal/protocol"
	"omnichest3d/helper/internal/winpath"
)

// Open the share: offered for a request whose library's share is closed
// and carried out once it opens, and offered when the library is looked
// for and no open share holds it.

const testShare = "smb://tower/Software"

// closedShare is a desktop that opens shares, whose library's folder is
// on a share it opened before and that has closed since, as at a logout.
func closedShare() *fakeDesktop {
	desk := newFakeDesktop()
	desk.opensShares = true
	desk.shareAddress, desk.shareRoot = testShare, `M:\`
	desk.closed = true
	// The library's own folder, there again once the share opens.
	desk.dirs = map[string]bool{testLocal: true}
	return desk
}

func TestAClosedShareIsOfferedAndTheModelOpensOnceItIs(t *testing.T) {
	server := newFakeServer(t)
	server.send(openRequest("r-1"))
	desk := closedShare()
	desk.ask.asks = []desktop.Answer{desktop.Yes}
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "r-1 answered", func() bool { _, ok := server.result("r-1"); return ok })
	result, _ := server.result("r-1")
	if result.OK || result.Error != protocol.ErrShareClosed || !strings.Contains(result.Detail, "its share, "+testShare+", is not open") {
		t.Errorf("the request was answered %+v", result)
	}
	eventually(t, "the model opened", func() bool { launches, _, _, _ := desk.recorded(); return len(launches) == 1 })
	if !desk.ask.wasAsked("part.stl could not be opened in PrusaSlicer: the share it is on, smb://tower/Software, " +
		"is not open on this computer.\n\nOpen the share now? The desktop asks for a password if it needs one, " +
		"and it opens once the share is open. [Open the share||Not now]") {
		t.Errorf("the offer reads %v", desk.ask.askedList())
	}
	if opened := desk.opened(); !slices.Equal(opened, []string{testShare}) {
		t.Errorf("shares opened: %v", opened)
	}
	launches, _, _, _ := desk.recorded()
	if launches[0].args[len(launches[0].args)-1] != testModelFile {
		t.Errorf("launched %+v", launches)
	}
	if !desk.tray.noted("Opening part.stl in PrusaSlicer.") {
		t.Errorf("notes: %v", desk.tray.noteList())
	}
}

// TestTheAdminsSpellingIsShown: gvfs writes a share's folder in lower
// case; where the server names the same share, its spelling is the one
// said and opened.
func TestTheAdminsSpellingIsShown(t *testing.T) {
	server := newFakeServer(t)
	server.share = testShare
	server.send(openRequest("r-1"))
	desk := closedShare()
	desk.shareAddress = "smb://tower/software"
	desk.ask.asks = []desktop.Answer{desktop.Yes}
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	eventually(t, "the model opened", func() bool { launches, _, _, _ := desk.recorded(); return len(launches) == 1 })
	if !desk.ask.wasAsked("the share it is on, smb://tower/Software, is not open") || !slices.Equal(desk.opened(), []string{testShare}) {
		t.Errorf("asked %v, opened %v", desk.ask.askedList(), desk.opened())
	}
}

func TestNotNowOpensNothing(t *testing.T) {
	server := newFakeServer(t)
	server.send(openRequest("r-1"))
	desk := closedShare()
	desk.ask.asks = []desktop.Answer{desktop.Cancelled}
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "the offer", func() bool { return desk.ask.count("ask") == 1 })
	time.Sleep(300 * time.Millisecond)
	if opened := desk.opened(); len(opened) != 0 {
		t.Errorf("a share was opened: %v", opened)
	}
	if launches, _, _, _ := desk.recorded(); len(launches) != 0 {
		t.Errorf("launched %+v", launches)
	}
}

func TestOneOfferAtATimeAndOnlyItsRequestIsCarriedOut(t *testing.T) {
	server := newFakeServer(t)
	server.send(openRequest("r-1"))
	desk := closedShare()
	desk.ask.asks = []desktop.Answer{desktop.Yes}
	desk.ask.askGate = make(chan struct{})
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "the offer is up", func() bool { return desk.ask.count("ask") == 1 })
	server.send(openRequest("r-2"))
	eventually(t, "r-2 answered", func() bool { _, ok := server.result("r-2"); return ok })
	if result, _ := server.result("r-2"); result.Error != protocol.ErrShareClosed {
		t.Errorf("r-2 was answered %+v", result)
	}
	close(desk.ask.askGate)
	eventually(t, "r-1 carried out", func() bool { launches, _, _, _ := desk.recorded(); return len(launches) == 1 })
	time.Sleep(300 * time.Millisecond)
	if n := desk.ask.count("ask"); n != 1 {
		t.Errorf("%d offers; one at a time: %v", n, desk.ask.askedList())
	}
	if launches, _, _, _ := desk.recorded(); len(launches) != 1 {
		t.Errorf("r-2 was carried out too: %+v", launches)
	}
}

func TestAShareThatDoesNotOpenIsSaid(t *testing.T) {
	server := newFakeServer(t)
	server.send(openRequest("r-1"))
	desk := closedShare()
	desk.ask.asks = []desktop.Answer{desktop.Yes}
	desk.openShare = func(string) (string, error) { return "", errors.New("time is up") }
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "the failure said", func() bool {
		return desk.tray.noted("The share smb://tower/Software did not open, so part.stl was not opened.")
	})
	if launches, _, _, _ := desk.recorded(); len(launches) != 0 {
		t.Errorf("launched %+v", launches)
	}
}

// TestAMovedKioFuseFolderIsFollowed: kio-fuse names its folder afresh at
// each login, so the library's folder in it is found at the same place
// in the share as it opened, and kept there.
func TestAMovedKioFuseFolderIsFollowed(t *testing.T) {
	const (
		oldRoot = "/run/user/1000/kio-fuse-AAAAAA/smb/tower/Software"
		newRoot = "/run/user/1000/kio-fuse-BBBBBB/smb/tower/Software"
	)
	oldLocal, newLocal := oldRoot+"/3DPrinting/Models", newRoot+"/3DPrinting/Models"
	server := newFakeServer(t)
	server.send(openRequest("r-1"))
	store := pairedStore(t, server.URL)
	cfg, _ := store.Load()
	cfg.SetLibrary(config.Library{ServerRoot: testRoot, Label: "Models", Path: oldLocal})
	if err := store.Save(cfg); err != nil {
		t.Fatal(err)
	}
	desk := closedShare()
	desk.shareRoot = oldRoot
	desk.ask.asks = []desktop.Answer{desktop.Yes}
	moved := winpath.Join(newLocal, "Pack A", "part.stl")
	desk.files[moved] = true
	desk.openShare = func(string) (string, error) {
		desk.mu.Lock()
		defer desk.mu.Unlock()
		desk.closed = false
		return newRoot, nil
	}
	start(t, store, desk)

	eventually(t, "the model opened", func() bool { launches, _, _, _ := desk.recorded(); return len(launches) == 1 })
	launches, _, _, _ := desk.recorded()
	if got := launches[0].args[len(launches[0].args)-1]; got != moved {
		t.Errorf("opened %q, want %q", got, moved)
	}
	saved, _ := store.Load()
	if l, _ := saved.LibraryFor(testRoot); l.Path != newLocal {
		t.Errorf("the library's folder is now %q, want %q", l.Path, newLocal)
	}
}

// TestAShareTheDesktopCannotOpenKeepsTodaysWords: a kernel mount, or a
// folder on no share, is answered as before, and nothing is offered.
func TestAShareTheDesktopCannotOpenKeepsTodaysWords(t *testing.T) {
	server := newFakeServer(t)
	server.send(openRequest("r-1"))
	desk := closedShare()
	desk.shareRoot = "" // ShareOf knows no share for the folder
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "r-1 answered", func() bool { _, ok := server.result("r-1"); return ok })
	result, _ := server.result("r-1")
	if result.Error != protocol.ErrNotFound || !strings.Contains(result.Detail, "is its share open on this computer?") {
		t.Errorf("answered %+v", result)
	}
	time.Sleep(300 * time.Millisecond)
	if n := desk.ask.count("ask"); n != 0 {
		t.Errorf("an offer was made: %v", desk.ask.askedList())
	}
}

// --- looking for the library -------------------------------------------

func TestTheSearchOffersToOpenTheShareAndLooksAgain(t *testing.T) {
	server := newFakeServer(t)
	server.share = testShare
	desk := newFakeDesktop()
	desk.opensShares = true
	desk.found = nil
	desk.openShare = func(string) (string, error) {
		desk.mu.Lock()
		defer desk.mu.Unlock()
		desk.found = &library.Match{Path: "/run/user/1000/gvfs/smb-share:server=tower,share=software/Models", Found: 2, Of: 2}
		return "/run/user/1000/gvfs/smb-share:server=tower,share=software", nil
	}
	desk.ask.asks = []desktop.Answer{desktop.Yes}
	desk.ask.threeWay = []desktop.Answer{desktop.Yes}
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	eventually(t, "the share known", func() bool { return waitedOnce(server) })
	desk.tray.item(t, "Library folder").Do()
	eventually(t, "the folder found", func() bool { return desk.ask.wasAsked("seems to see the server's library Models") })
	if !desk.ask.wasAsked("None of the shares this computer has open holds it. The server says it is on " +
		"smb://tower/Software.\n\nOpen the share - the desktop opens it, and asks for a password if it needs one.\n" +
		"Choose the folder - pick it by hand.\nCancel - not now. [Open the share|Choose the folder…|Cancel]") {
		t.Errorf("the offer reads %v", desk.ask.askedList())
	}
	eventually(t, "saved", func() bool {
		saved, _ := store.Load()
		l, _ := saved.LibraryFor(testRoot)
		return strings.HasSuffix(l.Path, "share=software/Models")
	})
	if shares := serverShares(t, desk); !slices.Contains(shares, testShare) {
		t.Errorf("the search was not told the share: %v", shares)
	}
}

func TestChooseTheFolderGoesStraightToThePicker(t *testing.T) {
	server := newFakeServer(t)
	server.share = testShare
	desk := newFakeDesktop()
	desk.opensShares = true
	desk.found = nil
	desk.ask.asks = []desktop.Answer{desktop.No}
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "a wait", func() bool { return waitedOnce(server) })
	desk.tray.item(t, "Library folder").Do()
	eventually(t, "the picker", func() bool { return desk.ask.count("choose folder") == 1 })
	if desk.ask.count("question") != 0 || len(desk.opened()) != 0 {
		t.Errorf("asked %v, opened %v", desk.ask.askedList(), desk.opened())
	}
}

func TestWithNoAddressTheSearchSaysWhatItSaidBefore(t *testing.T) {
	server := newFakeServer(t)
	desk := newFakeDesktop()
	desk.opensShares = true
	desk.found = nil
	start(t, pairedStore(t, server.URL), desk)

	desk.tray.item(t, "Library folder").Do()
	eventually(t, "the folder asked for", func() bool { return desk.ask.wasAsked("Choose the folder where") })
	if !desk.ask.wasAsked("Open the share first.\n\nFor example /srv/models.") || desk.ask.count("ask") != 0 {
		t.Errorf("asked %v", desk.ask.askedList())
	}
}

func TestAShareOpenedWithoutTheLibrarySaysSo(t *testing.T) {
	server := newFakeServer(t)
	server.share = testShare
	desk := newFakeDesktop()
	desk.opensShares = true
	desk.found = nil
	desk.openShare = func(string) (string, error) { return "/run/user/1000/gvfs/smb-share:server=tower,share=software", nil }
	desk.ask.asks = []desktop.Answer{desktop.Yes}
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "a wait", func() bool { return waitedOnce(server) })
	desk.tray.item(t, "Library folder").Do()
	eventually(t, "the folder asked for", func() bool {
		return desk.ask.wasAsked("The share smb://tower/Software is open, but none of the library's sample folders is in it.")
	})
	if n := desk.ask.count("ask"); n != 1 {
		t.Errorf("offered %d times: %v", n, desk.ask.askedList())
	}
}

// waitedOnce is whether a wait has answered - a second has begun - so
// the server's libraries, and the share among them, are known.
func waitedOnce(server *fakeServer) bool {
	return server.waits() > 1
}

func serverShares(t *testing.T, desk *fakeDesktop) []string {
	t.Helper()
	desk.mu.Lock()
	defer desk.mu.Unlock()
	return slices.Clone(desk.searchShares)
}

// --- a share on a host this computer does not reach -------

// lookThere is the question the Windows helper asks before it looks in
// testShare.
const lookThere = "yes no cancel: The server says the library Models is on \\\\tower\\Software. Look there?\n\n" +
	"Yes.\nNo, and don't ask again.\nCancel - not this time."

// windowsDesk is a Windows desktop (OpensShares false) on which no mapped
// drive holds the library, which is when the share the server names
// comes up.
func windowsDesk() *fakeDesktop {
	desk := newFakeDesktop()
	desk.found = nil
	return desk
}

// findTheLibrary picks the library's line in the menu once the server
// has named its share, and waits for the search to have run `searches`
// times in all.
func findTheLibrary(t *testing.T, server *fakeServer, desk *fakeDesktop, searches int) {
	t.Helper()
	eventually(t, "the share known", func() bool { return waitedOnce(server) })
	desk.tray.item(t, "Library folder").Do()
	eventually(t, "the search", func() bool { return len(serverShares(t, desk)) == searches })
}

func savedAnswer(t *testing.T, store *config.Store, address string) (look, asked bool) {
	t.Helper()
	saved, err := store.Load()
	if err != nil {
		t.Fatal(err)
	}
	return saved.ShareAnswer(address)
}

func TestAShareOnAnotherHostIsNotTriedBeforeThePersonSaysSo(t *testing.T) {
	server := newFakeServer(t)
	server.share = testShare
	desk := windowsDesk()
	var before []string
	desk.ask.onThreeWay = func() { before = serverShares(t, desk) }
	desk.ask.threeWay = []desktop.Answer{desktop.Yes}
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	findTheLibrary(t, server, desk, 2)
	eventually(t, "the picker offered", func() bool { return desk.ask.wasAsked("Choose the folder where") })
	if !desk.ask.wasAsked(lookThere) {
		t.Errorf("asked %v", desk.ask.askedList())
	}
	if !slices.Equal(before, []string{""}) {
		t.Errorf("searched %q before the question", before)
	}
	if shares := serverShares(t, desk); !slices.Equal(shares, []string{"", testShare}) {
		t.Errorf("searched %q", shares)
	}
	if look, asked := savedAnswer(t, store, testShare); !look || !asked {
		t.Errorf("kept look=%v asked=%v", look, asked)
	}

	// Asked once: from now on it is tried at once.
	desk.tray.item(t, "Library folder").Do()
	eventually(t, "the second search", func() bool { return len(serverShares(t, desk)) == 3 })
	if shares := serverShares(t, desk); shares[2] != testShare || desk.ask.count("yes no cancel") != 1 {
		t.Errorf("searched %q, asked %v", shares, desk.ask.askedList())
	}
}

func TestNoIsKeptAndTheShareIsNeverTried(t *testing.T) {
	server := newFakeServer(t)
	server.share = testShare
	desk := windowsDesk()
	desk.ask.threeWay = []desktop.Answer{desktop.No}
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	findTheLibrary(t, server, desk, 1)
	eventually(t, "the picker offered", func() bool { return desk.ask.count("question") == 1 })
	if look, asked := savedAnswer(t, store, testShare); look || !asked {
		t.Errorf("kept look=%v asked=%v", look, asked)
	}

	desk.tray.item(t, "Library folder").Do()
	eventually(t, "the picker offered again", func() bool { return desk.ask.count("question") == 2 })
	if shares := serverShares(t, desk); !slices.Equal(shares, []string{"", ""}) || desk.ask.count("yes no cancel") != 1 {
		t.Errorf("searched %q, asked %v", shares, desk.ask.askedList())
	}
}

func TestNotThisTimeKeepsNothingAndOffersNoPicker(t *testing.T) {
	server := newFakeServer(t)
	server.share = testShare
	desk := windowsDesk()
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	findTheLibrary(t, server, desk, 1)
	eventually(t, "asked", func() bool { return desk.ask.count("yes no cancel") == 1 })
	desk.tray.item(t, "Library folder").Do()
	eventually(t, "asked again", func() bool { return desk.ask.count("yes no cancel") == 2 })
	if _, asked := savedAnswer(t, store, testShare); asked {
		t.Error("an answer was kept")
	}
	if shares := serverShares(t, desk); !slices.Equal(shares, []string{"", ""}) || desk.ask.count("question") != 0 {
		t.Errorf("searched %q, asked %v", shares, desk.ask.askedList())
	}
}

func TestAShareOnAHostTheComputerReachesIsTriedAtOnce(t *testing.T) {
	for _, c := range []struct {
		name, share string
		mapped      []string
	}{
		{"a mapped drive's host", testShare, []string{"nas", "TOWER"}},
		{"the server's own host", "smb://127.0.0.1/Software", nil},
	} {
		t.Run(c.name, func(t *testing.T) {
			server := newFakeServer(t)
			server.share = c.share
			desk := windowsDesk()
			desk.mappedHosts = c.mapped
			start(t, pairedStore(t, server.URL), desk)

			findTheLibrary(t, server, desk, 1)
			eventually(t, "the picker offered", func() bool { return desk.ask.count("question") == 1 })
			if shares := serverShares(t, desk); shares[0] != c.share || desk.ask.count("yes no cancel") != 0 {
				t.Errorf("searched %q, asked %v", shares, desk.ask.askedList())
			}
		})
	}
}

func TestALibraryOnAMappedDriveAsksNothingOfTheShare(t *testing.T) {
	server := newFakeServer(t)
	server.share = testShare
	desk := newFakeDesktop() // a mapped drive holds the library
	start(t, pairedStore(t, server.URL), desk)

	findTheLibrary(t, server, desk, 1)
	eventually(t, "the folder found", func() bool { return desk.ask.wasAsked("seems to see the server's library Models") })
	if shares := serverShares(t, desk); shares[0] != "" || desk.ask.wasAsked("Look there?") {
		t.Errorf("searched %q, asked %v", shares, desk.ask.askedList())
	}
}

func TestAnAddressTheServerWouldRefuseIsNeitherTriedNorAskedAbout(t *testing.T) {
	server := newFakeServer(t)
	server.share = "smb://evil host/sh are"
	desk := windowsDesk()
	start(t, pairedStore(t, server.URL), desk)

	findTheLibrary(t, server, desk, 1)
	eventually(t, "the picker offered", func() bool { return desk.ask.count("question") == 1 })
	if shares := serverShares(t, desk); shares[0] != "" || desk.ask.count("yes no cancel") != 0 {
		t.Errorf("searched %q, asked %v", shares, desk.ask.askedList())
	}
}
