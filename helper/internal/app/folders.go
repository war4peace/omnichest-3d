package app

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"time"

	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/library"
	"omnichest3d/helper/internal/protocol"
)

// The server's folders that are no library: its download folder, which
// the Import page's Open download folder shows on this computer, and its
// print folders, in which a print's Open folder shows its file. Only an
// admin's computer is told of the download folder, and everyone's of the
// print folders.
//
// Each is found as a library's folder is, among the mapped drives and the
// open shares, by a few of the files in it. They differ in that the
// helper looks for them by itself, asks nothing, and uses what it is
// certain of: such a folder is only ever shown, never a place a file is
// opened from. A folder it cannot find it keeps quiet about; the menu's
// Download folder or Print folder chooses one by hand, as a library's
// line does.

const (
	// lookAgain is how long the helper waits before it looks again for a
	// folder it did not find: the folder was empty, or its drive or share
	// was not there yet.
	lookAgain = 10 * time.Minute
	// enoughSamples is how many files found, every one asked for, tell
	// the folder from another whatever its name.
	enoughSamples = 3
)

// folderKind is which of the server's folders a root is.
type folderKind int

const (
	aLibrary folderKind = iota
	theDownloads
	aPrintFolder
)

// heardFolders keeps what the server says of its download folder and its
// print folders, as whoami and every wait say it, and looks here for
// those this computer has no folder for. No download folder is a server
// from before it, or an account that is no admin's.
func (a *App) heardFolders(downloads *protocol.Downloads, prints []protocol.ServerLibrary) {
	a.mu.Lock()
	a.downloads, a.prints = downloads, prints
	var due []string
	missing := func(root string, has bool) {
		if root != "" && !has && time.Since(a.looked[root]) >= lookAgain {
			a.looked[root] = time.Now()
			due = append(due, root)
		}
	}
	if downloads != nil {
		_, has := a.cfg.DownloadsFor(downloads.Root)
		missing(downloads.Root, has)
	}
	for _, folder := range prints {
		_, has := a.cfg.PrintsFor(folder.Root)
		missing(folder.Root, has)
	}
	a.mu.Unlock()
	if len(due) > 0 {
		go func() {
			for _, root := range due {
				a.lookForFolder(root)
			}
		}()
	}
}

// serverDownloads is the server's download folder as last heard, or nil.
func (a *App) serverDownloads() *protocol.Downloads {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.downloads
}

// serverPrints are the server's print folders as last heard.
func (a *App) serverPrints() []protocol.ServerLibrary {
	a.mu.Lock()
	defer a.mu.Unlock()
	return append([]protocol.ServerLibrary{}, a.prints...)
}

// kindOf is which of the server's folders is at `root`: as the server
// last said, or, before it has, as this computer kept it. What the
// server calls a library is one, though it was a print folder before.
func (a *App) kindOf(root string) folderKind {
	at := func(folder protocol.ServerLibrary) bool { return folder.Root == root }
	cfg := a.config()
	server := a.serverDownloads()
	_, isDownloads := cfg.DownloadsFor(root)
	_, isPrints := cfg.PrintsFor(root)
	switch {
	case root == "":
		return aLibrary
	case server != nil && server.Root == root:
		return theDownloads
	case slices.ContainsFunc(a.serverPrints(), at):
		return aPrintFolder
	case slices.ContainsFunc(a.serverLibraries(), at):
		return aLibrary
	case isDownloads:
		return theDownloads
	case isPrints:
		return aPrintFolder
	}
	return aLibrary
}

// folderFor is this computer's folder for the server's folder at `root`,
// whichever kind it is.
func (a *App) folderFor(root string) (config.Library, bool) {
	switch a.kindOf(root) {
	case theDownloads:
		return a.config().DownloadsFor(root)
	case aPrintFolder:
		return a.config().PrintsFor(root)
	}
	return a.config().LibraryFor(root)
}

// keepFolder saves this computer's folder for the server's folder at
// `l.ServerRoot`, whichever kind it is.
func (a *App) keepFolder(l config.Library) {
	kind := a.kindOf(l.ServerRoot)
	a.saveConfig(func(c *config.Config) {
		switch kind {
		case theDownloads:
			c.Downloads = &l
		case aPrintFolder:
			c.SetPrints(l)
		default:
			c.SetLibrary(l)
		}
	})
}

// samplesOf asks the server what to look for in its folder at `root`:
// pack folders of a library, files waiting in the download folder, or
// print files in a print folder.
func (a *App) samplesOf(ctx context.Context, client *protocol.Client, root string) (protocol.Samples, error) {
	switch a.kindOf(root) {
	case theDownloads:
		return client.DownloadsSamples(ctx)
	case aPrintFolder:
		samples, err := client.PrintsSamples(ctx, root)
		for _, folder := range a.serverPrints() {
			if folder.Root == root {
				samples.Label = folder.Label
			}
		}
		return samples, err
	}
	return client.LibrarySamples(ctx, root)
}

// lookForFolder looks for the server's download folder or a print folder
// and uses it when it is certain of it, saying so once. It opens no
// window: a share on a host the person would have to be asked about first
// (shareToTry) is not tried.
func (a *App) lookForFolder(root string) {
	client := a.currentClient()
	if client == nil || !client.HasKey() {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), searchTimeout+askTimeout)
	defer cancel()
	samples, err := a.samplesOf(ctx, client, root)
	words := a.wordsFor(root, samples.Label)
	if err != nil {
		a.log.Warn("the server did not say what to find the "+words.The+" by", "server_root", root, "error", err)
		return
	}
	if len(samples.Samples) == 0 || samples.LibraryRoot != root {
		a.log.Info("nothing to find the "+words.The+" by", "server_root", root)
		return
	}
	share, _ := a.shareToTry(a.serverShare(root))
	searchCtx, stop := context.WithTimeout(ctx, searchTimeout)
	found := a.desk.SearchLibrary(searchCtx, root, share, samples.Samples)
	stop()
	if found == nil {
		a.log.Info("the "+words.The+" was not found", "server_root", root)
		return
	}
	if !a.certain(*found, root) {
		a.log.Info("a folder is not certain to be the "+words.The, "server_root", root, "path", found.Path,
			"files", fmt.Sprintf("%d of %d", found.Found, found.Of))
		return
	}
	if _, has := a.folderFor(root); has {
		return // chosen in the menu meanwhile
	}
	a.useShownFolder(root, samples.Label, *found)
}

// certain is whether a folder found is the server's beyond a person's
// need to confirm it: every file asked for is there, and there were
// enough of them, or the folder has the server's name for it.
func (a *App) certain(found library.Match, serverRoot string) bool {
	if found.Of == 0 || found.Found < found.Of {
		return false
	}
	if found.Of >= enoughSamples {
		return true
	}
	names := []string{protocol.LastFolder(found.Path), protocol.LastFolder(found.Local())}
	// gvfs names a share's folder smb-share:server=tower,share=stl_dl.
	if address, begins := a.desk.ShareOf(found.Path); address != "" && begins == found.Path {
		names = append(names, protocol.LastFolder(address))
	}
	want := protocol.LastFolder(serverRoot)
	return slices.ContainsFunc(names, func(name string) bool { return strings.EqualFold(name, want) })
}

// useShownFolder keeps the folder found or chosen for the download folder
// or a print folder, and says where it is.
func (a *App) useShownFolder(serverRoot, label string, match library.Match) {
	a.keepFolder(config.Library{ServerRoot: serverRoot, Label: label, Path: match.Path, UNC: match.UNC})
	words := a.wordsFor(serverRoot, label)
	a.log.Info(words.The+" set", "server_root", serverRoot, "path", match.Path, "unc", match.UNC)
	a.Notify(Title, "The server's "+words.The+" is "+match.Local()+" on this computer.")
}

// folderWords are how the dialogs that find a folder name what they look
// for: a library, the download folder or a print folder.
type folderWords struct {
	// Kind is what it is: "library", "download folder".
	Kind string
	// The is what follows "the": "library Models", "download folder".
	The string
	// Samples is what was looked for in it: "sample folders from the
	// library".
	Samples string
	// Wanted is the same where none was there: "sample folders from the
	// library", "files waiting in the download folder".
	Wanted string
	// None begins the sentence for a share that holds none of them.
	None string
	// Empty says why there is nothing to look for it by; "" for a
	// library, which is looked for all the same.
	Empty string
	// Picker is the folder picker's title.
	Picker string
	// Line is the helper's menu line to choose again by.
	Line string
}

func (a *App) wordsFor(root, label string) folderWords {
	switch a.kindOf(root) {
	case theDownloads:
		return folderWords{
			Kind:    "download folder",
			The:     "download folder",
			Samples: "files waiting in it",
			Wanted:  "files waiting in the download folder",
			None:    "none of the files waiting in the download folder is in it",
			Empty:   "The download folder is empty, so the helper cannot look for it.",
			Picker:  "The download folder on this computer",
			Line:    "Choose Download folder in the helper's menu",
		}
	case aPrintFolder:
		the := "print folder"
		if label != "" && len(a.serverPrints()) > 1 {
			the += " " + label
		}
		return folderWords{
			Kind:    "print folder",
			The:     the,
			Samples: "print files in it",
			Wanted:  "print files in the " + the,
			None:    "none of the print files in the " + the + " is in it",
			Empty:   "The server has found no print files in it yet, so the helper cannot look for it.",
			Picker:  "The " + the + " on this computer",
			Line:    "Choose Print folder in the helper's menu",
		}
	}
	return folderWords{
		Kind:    "library",
		The:     "library " + label,
		Samples: "sample folders from the library",
		Wanted:  "sample folders from the library",
		None:    "none of the library's sample folders is in it",
		Picker:  "The folder for " + label + " on this computer",
		Line:    "Choose this library's line in the helper's menu",
	}
}
