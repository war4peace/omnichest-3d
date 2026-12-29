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

// The server's download folder: found by the helper itself and used
// only when it is certain of it, chosen from the menu otherwise, and
// shown when the Import page asks.

const (
	testDownloads      = "/mnt/nas/stl_dl"
	testDownloadsLocal = `\\tower\stl_dl`
	testDownloadsShare = "smb://tower/stl_dl"
)

func openDownloads(id string) protocol.Request {
	return protocol.Request{ID: id, Kind: protocol.KindOpenDownloads, LibraryRoot: testDownloads}
}

// downloading is a server that tells this computer of its download
// folder, with `files` waiting in it.
func downloading(t *testing.T, files ...string) *fakeServer {
	server := newFakeServer(t)
	server.downloads = &protocol.Downloads{Root: testDownloads, Share: testDownloadsShare}
	for _, file := range files {
		server.waiting = append(server.waiting, []string{file})
	}
	return server
}

// seeing is a desktop on which the search finds `match` for the download
// folder, which is there.
func seeing(match *library.Match) *fakeDesktop {
	desk := newFakeDesktop()
	desk.foundAt = map[string]*library.Match{testDownloads: match}
	desk.dirs = map[string]bool{testDownloadsLocal: true}
	return desk
}

func (s *fakeServer) looks() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.lookedIn
}

// TestTheDownloadFolderIsFoundUnaskedAndShown is the whole of it: told
// of the folder, the helper looks for it, says once where it is, tells
// the server it has it, and opens it, with no dialog.
func TestTheDownloadFolderIsFoundUnaskedAndShown(t *testing.T) {
	server := downloading(t, "one.zip", "two.rar", "three.7z")
	server.send(openDownloads("d-1"))
	desk := seeing(&library.Match{Path: testDownloadsLocal, Found: 3, Of: 3})
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	eventually(t, "the folder opened", func() bool { _, ok := server.result("d-1"); return ok })
	if result, _ := server.result("d-1"); !result.OK {
		t.Errorf("answered %+v", result)
	}
	if _, _, folders, _ := desk.recorded(); !slices.Equal(folders, []string{testDownloadsLocal}) {
		t.Errorf("opened %v", folders)
	}
	if asked := desk.ask.askedList(); len(asked) != 0 {
		t.Errorf("the helper asked %v", asked)
	}
	for _, note := range []string{
		`The server's download folder is \\tower\stl_dl on this computer.`,
		"Opening the download folder in the test file manager.",
	} {
		if !desk.tray.noted(note) {
			t.Errorf("not said: %q in %v", note, desk.tray.noteList())
		}
	}
	saved, _ := store.Load()
	if l, ok := saved.DownloadsFor(testDownloads); !ok || l.Path != testDownloadsLocal {
		t.Errorf("saved %+v", saved.Downloads)
	}
	if len(saved.Libraries) != 1 {
		t.Errorf("the download folder is among the libraries: %+v", saved.Libraries)
	}
	if item := desk.tray.item(t, "Download folder"); item.Label != `Download folder: \\tower\stl_dl…` {
		t.Errorf("the menu says %q", item.Label)
	}
	state, _ := server.lastState()
	if state.Downloads == nil || *state.Downloads.Root != testDownloads || len(state.Libraries) != 1 {
		t.Errorf("the wait told the server %+v", state)
	}
}

// TestAFolderNotCertainIsNotTaken: one the search found with a file
// missing, or by a single file in a folder of another name, is left to
// the person, and nothing is said.
func TestAFolderNotCertainIsNotTaken(t *testing.T) {
	for _, c := range []struct {
		what  string
		files []string
		match library.Match
	}{
		{"a file was missing", []string{"one.zip", "two.rar", "three.7z"}, library.Match{Path: testDownloadsLocal, Found: 2, Of: 3}},
		{"one file, in a folder of another name", []string{"one.zip"}, library.Match{Path: `V:\Backup`, Found: 1, Of: 1}},
	} {
		t.Run(c.what, func(t *testing.T) {
			server := downloading(t, c.files...)
			desk := seeing(&c.match)
			store := pairedStore(t, server.URL)
			start(t, store, desk)

			eventually(t, "looked for", func() bool { return server.looks() == 1 })
			time.Sleep(300 * time.Millisecond)
			if saved, _ := store.Load(); saved.Downloads != nil {
				t.Errorf("taken: %+v", saved.Downloads)
			}
			if notes, asked := desk.tray.noteList(), desk.ask.askedList(); len(notes)+len(asked) != 0 {
				t.Errorf("said %v, asked %v", notes, asked)
			}
			if item := desk.tray.item(t, "Download folder"); item.Label != "Download folder: not set…" {
				t.Errorf("the menu says %q", item.Label)
			}
		})
	}
}

// TestTheServersNameForTheFolderMakesOneFileEnough: a nearly empty
// download folder is taken by its name, a mapped drive's share and
// gvfs's folder included.
func TestTheServersNameForTheFolderMakesOneFileEnough(t *testing.T) {
	const gvfs = "/run/user/1000/gvfs/smb-share:server=tower,share=stl_dl"
	a := &App{desk: &fakeDesktop{shareAddress: testDownloadsShare, shareRoot: gvfs}}
	for _, match := range []library.Match{
		{Path: testDownloadsLocal, Found: 1, Of: 1},
		{Path: `S:\`, UNC: `\\tower\STL_DL`, Found: 2, Of: 2},
		{Path: "/Volumes/stl_dl", Found: 1, Of: 1},
		{Path: gvfs, Found: 1, Of: 1},
	} {
		if !a.certain(match, testDownloads) {
			t.Errorf("not taken: %+v", match)
		}
	}
	for _, match := range []library.Match{
		{Path: testDownloadsLocal, Found: 0, Of: 0},
		{Path: gvfs + "/old", Found: 1, Of: 1},
	} {
		if a.certain(match, testDownloads) {
			t.Errorf("taken: %+v", match)
		}
	}
}

// TestNothingIsLookedForWithoutADownloadFolder: an account that is no
// admin's, or a server from before it, names none: no search, no line in
// the menu, nothing told to the server.
func TestNothingIsLookedForWithoutADownloadFolder(t *testing.T) {
	server := newFakeServer(t)
	desk := seeing(&library.Match{Path: testDownloadsLocal, Found: 3, Of: 3})
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "a wait answered", func() bool { return waitedOnce(server) })
	if server.looks() != 0 {
		t.Error("the helper looked for a folder the server did not name")
	}
	for _, item := range desk.tray.items() {
		if strings.HasPrefix(item.Label, "Download folder") {
			t.Errorf("the menu has %q", item.Label)
		}
	}
	if state, _ := server.lastState(); state.Downloads != nil {
		t.Errorf("the wait told the server %+v", state)
	}
}

// TestAnEmptyDownloadFolderIsNotLookedForAtEveryWait: a look that found
// nothing is not made again until lookAgain has passed; a folder the
// server names at another path is looked for at once.
func TestAnEmptyDownloadFolderIsNotLookedForAtEveryWait(t *testing.T) {
	server := downloading(t)
	desk := seeing(nil)
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "looked for", func() bool { return server.looks() == 1 })
	eventually(t, "two more waits", func() bool {
		server.mu.Lock()
		defer server.mu.Unlock()
		return len(server.states) >= 3
	})
	if looks := server.looks(); looks != 1 {
		t.Errorf("looked for %d times", looks)
	}
	server.mu.Lock()
	server.downloads = &protocol.Downloads{Root: "/mnt/other/downloads"}
	server.mu.Unlock()
	eventually(t, "the new one looked for", func() bool { return server.looks() == 2 })
}

// TestTheMenusLineFindsItInItsOwnWords: on a desktop whose share is
// closed, the menu's Download folder offers to open it by the address the
// server worked out, then asks before it uses what it found.
func TestTheMenusLineFindsItInItsOwnWords(t *testing.T) {
	server := downloading(t, "one.zip", "two.rar")
	desk := seeing(nil)
	desk.opensShares = true
	desk.openShare = func(string) (string, error) {
		desk.mu.Lock()
		defer desk.mu.Unlock()
		desk.foundAt[testDownloads] = &library.Match{Path: "/Volumes/stl_dl", Found: 2, Of: 2}
		return "/Volumes/stl_dl", nil
	}
	desk.ask.asks = []desktop.Answer{desktop.Yes}
	desk.ask.threeWay = []desktop.Answer{desktop.Yes}
	store := pairedStore(t, server.URL)
	start(t, store, desk)

	eventually(t, "looked for", func() bool { return server.looks() == 1 })
	desk.tray.item(t, "Download folder").Do()
	eventually(t, "the folder kept", func() bool {
		saved, _ := store.Load()
		l, ok := saved.DownloadsFor(testDownloads)
		return ok && l.Path == "/Volumes/stl_dl"
	})
	if !slices.Equal(desk.opened(), []string{testDownloadsShare}) {
		t.Errorf("shares opened: %v", desk.opened())
	}
	for _, part := range []string{
		"Choose the folder where this computer sees the server's download folder\n\n    /mnt/nas/stl_dl\n\n" +
			"None of the shares this computer has open holds it. The server says it is on smb://tower/stl_dl.",
		"This computer seems to see the server's download folder\n\n    /mnt/nas/stl_dl\n\nat\n\n    /Volumes/stl_dl\n\n" +
			"(2 of 2 files waiting in it were there.)",
	} {
		if !desk.ask.wasAsked(part) {
			t.Errorf("not asked: %q in %v", part, desk.ask.askedList())
		}
	}
	// The libraries' own state is as it was.
	eventually(t, "the tray says connected", func() bool {
		_, tip := desk.tray.state()
		return tip == Title+": Connected as workbench"
	})
}

// TestAnEmptyDownloadFolderIsSaidToBe, where a search by its files would
// have said no share holds it.
func TestAnEmptyDownloadFolderIsSaidToBe(t *testing.T) {
	server := downloading(t)
	desk := seeing(nil)
	desk.opensShares = true
	start(t, pairedStore(t, server.URL), desk)

	eventually(t, "looked for", func() bool { return server.looks() == 1 })
	desk.tray.item(t, "Download folder").Do()
	eventually(t, "asked for", func() bool {
		return desk.ask.wasAsked("The download folder is empty, so the helper cannot look for it.\n\nOK opens the folder picker.")
	})
}

// TestAClosedDownloadFolderIsOfferedAndOpened: its share closed, the
// helper says so, offers to open it, and then shows the folder.
func TestAClosedDownloadFolderIsOfferedAndOpened(t *testing.T) {
	server := downloading(t, "one.zip")
	server.send(openDownloads("d-1"))
	desk := closedShare()
	desk.foundAt = map[string]*library.Match{testDownloads: nil}
	desk.shareAddress, desk.shareRoot = "smb://tower/STL_DL", testDownloadsLocal
	desk.dirs = map[string]bool{testDownloadsLocal: true}
	desk.ask.asks = []desktop.Answer{desktop.Yes}
	store := pairedStore(t, server.URL)
	cfg, _ := store.Load()
	cfg.Downloads = &config.Library{ServerRoot: testDownloads, Path: testDownloadsLocal}
	if err := store.Save(cfg); err != nil {
		t.Fatal(err)
	}
	start(t, store, desk)

	eventually(t, "the folder opened", func() bool { _, _, folders, _ := desk.recorded(); return len(folders) == 1 })
	// The answer goes out beside the offer, so it can arrive after the folder opened.
	eventually(t, "d-1 answered", func() bool { _, ok := server.result("d-1"); return ok })
	if result, _ := server.result("d-1"); result.OK || result.Error != protocol.ErrShareClosed {
		t.Errorf("answered %+v", result)
	}
	if !desk.ask.wasAsked("The download folder could not be opened: the share it is on, smb://tower/stl_dl, is not open on " +
		"this computer.\n\nOpen the share now? The desktop asks for a password if it needs one, and it opens once the share is open.") {
		t.Errorf("the offer reads %v", desk.ask.askedList())
	}
	if !slices.Equal(desk.opened(), []string{testDownloadsShare}) {
		t.Errorf("shares opened: %v", desk.opened())
	}
}
