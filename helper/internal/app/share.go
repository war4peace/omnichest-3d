package app

import (
	"context"
	"fmt"
	"net/url"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"time"

	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/plaintext"
	"omnichest3d/helper/internal/protocol"
	netshare "omnichest3d/helper/internal/share"
)

// Opening the share a library is on. Only when the person presses *Open the
// share*, and only the library's share. On Windows and Linux the helper
// never opens one on its own; the Mac helper opens the libraries' shares
// again at every start (macdesk.ReopenShares). It never sees a password -
// the desktop asks for it in its own dialog - and never closes a share.

// shareWait is how long the helper waits for a share to open, which
// leaves time to type a password.
const shareWait = 3 * time.Minute

// Button names, where the desktop draws a button around any name.
const (
	openShareButton    = "Open the share"
	chooseFolderButton = "Choose the folder…"
	cancelButton       = "Cancel"
	notNowButton       = "Not now"
)

// shareOffer is whether a dialog offering to open a share for a request
// is queued or up: a request that comes meanwhile is answered
// share_closed, with no second dialog, and is not carried out later.
type shareOffer struct{ busy atomic.Bool }

// requests is what the relay hands each request to: the opener, and for
// a library whose share is closed, the offer to open it, made after the
// answer is sent, so the server is not kept waiting on a person.
type requests struct{ a *App }

func (r requests) Handle(req protocol.Request) protocol.Result {
	result := r.a.opener.Handle(req)
	if !result.OK && result.Error == protocol.ErrShareClosed {
		r.a.offerShare(req)
	}
	return result
}

// serverShare is the share the server says its folder at `root` is on - a
// library, the download folder or a print folder - or "": one the
// server's own parser would have let through.
func (a *App) serverShare(root string) string {
	share := ""
	if downloads := a.serverDownloads(); downloads != nil && downloads.Root == root {
		share = downloads.Share
	}
	for _, l := range append(a.serverPrints(), a.serverLibraries()...) {
		if l.Root == root {
			share = l.Share
		}
	}
	if address, ok := netshare.FromServer(share); ok {
		return address.URL()
	}
	return ""
}

// shareToTry is the share at `address` the Windows helper may try for
// the library `label` with the person's own sign-in, or "", and whether
// it may not yet only because the person has not been asked. A share on
// the server's own host, or on one a drive here is mapped to, is tried
// as before; any other only once the person has said to look there, and
// never once they have said not to. A desktop that opens a share only at
// the person's press is handed the address as before.
func (a *App) shareToTry(address string) (string, bool) {
	if address == "" || a.platform.OpensShares || a.trusts(address) {
		return address, false
	}
	look, asked := a.config().ShareAnswer(address)
	switch {
	case look:
		return address, false
	case asked:
		return "", false
	default:
		return "", true
	}
}

// trusts is whether this computer already reaches the host of the share
// at `address`: the host of the server the helper talks to, or one a
// network drive is mapped to.
func (a *App) trusts(address string) bool {
	s, ok := netshare.Parse(address)
	if !ok {
		return false
	}
	if u, err := url.Parse(a.config().Server); err == nil && strings.EqualFold(u.Hostname(), s.Server) {
		return true
	}
	return slices.ContainsFunc(a.desk.MappedHosts(), func(host string) bool { return strings.EqualFold(host, s.Server) })
}

// askToLook asks once whether to look for `what`, "library Models" or
// "download folder", in the share at `address`, which the server named
// on a host this computer does not already reach, and keeps a Yes or a
// No for that share.
func (a *App) askToLook(what, address string) desktop.Answer {
	s, _ := netshare.Parse(address)
	answer := a.ask.YesNoCancel("The server says the " + what + " is on " + s.UNC() + ". Look there?\n\n" +
		"Yes.\nNo, and don't ask again.\nCancel - not this time.")
	switch answer {
	case desktop.Yes, desktop.No:
		look := answer == desktop.Yes
		a.saveConfig(func(c *config.Config) { c.AnswerShare(address, look) })
		a.log.Info("asked whether to look in the share the server named", "share", address, "look", look)
	default:
		a.log.Info("asked whether to look in the share the server named", "share", address, "answer", "not this time")
	}
	return answer
}

// offerShare asks, for a request that found its library's share closed,
// whether to open it, and carries the request out once it is open.
func (a *App) offerShare(req protocol.Request) {
	if !a.offer.busy.CompareAndSwap(false, true) {
		a.log.Info("a request found its share closed while the helper was already offering to open one", "id", req.ID)
		return
	}
	queued := a.dialog(func() {
		defer a.offer.busy.Store(false)
		a.openShareFor(req)
	})
	if !queued {
		a.offer.busy.Store(false)
	}
}

func (a *App) openShareFor(req protocol.Request) {
	library, ok := a.folderFor(req.LibraryRoot)
	if !ok {
		return
	}
	address, oldRoot := a.desk.ShareOf(library.Local())
	if address == "" {
		return
	}
	// The admin's spelling, where the server names the same share: gvfs
	// writes its folder in lower case.
	if mine, ok := netshare.Parse(address); ok {
		if theirs, ok := netshare.Parse(a.serverShare(req.LibraryRoot)); ok && theirs.Is(mine) {
			address = theirs.URL()
		}
	}
	what, in := a.describe(req)
	start := what
	if req.Kind == protocol.KindOpenDownloads {
		start = "The download folder"
	}
	answer := a.ask.Ask(
		start+" could not be opened"+in+": the share it is on, "+address+", is not open on this computer.\n\n"+
			"Open the share now? The desktop asks for a password if it needs one, "+
			"and "+a.itOpens(req)+" once the share is open.",
		openShareButton, "", notNowButton)
	if answer != desktop.Yes {
		a.log.Info("the share was left closed", "share", address)
		return
	}
	opened, ok := a.openShare(address)
	if !ok {
		a.Notify(Title, "The share "+address+" did not open, so "+what+" was not opened.")
		return
	}
	if !a.followShare(req.LibraryRoot, library, oldRoot, opened) {
		folder, line := "the library's folder", "the library's line"
		switch a.kindOf(req.LibraryRoot) {
		case theDownloads:
			folder, what, line = "the download folder", "it", "Download folder"
		case aPrintFolder:
			folder, line = "the print folder", "Print folder"
		}
		a.Notify(Title, "The share "+address+" is open, but "+folder+" is not where it was in it, so "+
			what+" was not opened. Choose "+line+" in the helper's menu to find it again.")
		return
	}
	result := a.opener.Handle(req)
	if !result.OK {
		a.log.Warn("the request failed after its share was opened", "id", req.ID, "error", result.Error, "detail", result.Detail)
		a.Notify(Title, start+" could not be opened: "+clipDetail(result.Detail))
	}
}

// openShare asks the desktop to open the share, and waits for it.
func (a *App) openShare(address string) (string, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), shareWait)
	defer cancel()
	a.log.Info("opening a share", "share", address)
	folder, err := a.desk.OpenShare(ctx, address)
	if err != nil {
		a.log.Warn("the share did not open", "share", address, "error", err)
		return "", false
	}
	a.log.Info("the share is open", "share", address, "folder", folder)
	return folder, true
}

// followShare makes sure the library's folder is there once its share
// opened at `opened`. A share opened again where it was, as gvfs does,
// needs nothing. kio-fuse names its folder afresh at each login, so a
// library's folder in it moves with it - kept only where the server's
// sample folders are.
func (a *App) followShare(serverRoot string, library config.Library, oldRoot, opened string) bool {
	local := library.Local()
	if there, _ := a.desk.IsDirectory(local); there {
		return true
	}
	rel, err := filepath.Rel(oldRoot, local)
	if err != nil || strings.HasPrefix(rel, "..") {
		return false
	}
	moved := filepath.Join(opened, rel)
	if moved == local {
		return false
	}
	client := a.currentClient()
	if client == nil {
		return false
	}
	ctx, cancel := context.WithTimeout(context.Background(), searchTimeout+askTimeout)
	defer cancel()
	samples, err := a.samplesOf(ctx, client, serverRoot)
	if err != nil {
		a.log.Warn("the library samples could not be read", "server_root", serverRoot, "error", err)
		return false
	}
	match := a.desk.CheckLibrary(ctx, moved, samples.Samples)
	if match.Of > 0 && match.Found == 0 {
		a.log.Warn("the library's folder is not in the share as it opened", "from", local, "tried", moved)
		return false
	}
	a.keepFolder(config.Library{ServerRoot: serverRoot, Label: library.Label, Path: match.Path})
	a.log.Info("the library's folder moved with its share", "server_root", serverRoot, "from", local, "to", match.Path,
		"samples", fmt.Sprintf("%d of %d", match.Found, match.Of))
	return true
}

// describe names what a request asked for, and where, for the dialog:
// "LUNA 2-2 FIX.stl", " in PrusaSlicer".
func (a *App) describe(req protocol.Request) (what, in string) {
	last := func(path []string) string {
		if len(path) == 0 {
			return "the file"
		}
		return plaintext.Line(path[len(path)-1])
	}
	switch req.Kind {
	case protocol.KindOpen, protocol.KindOpenSliced:
		return last(req.Path), " in " + a.slicerName(req.Slicer)
	case protocol.KindOpenModels:
		return fmt.Sprintf("%d models", len(req.Models)), " in " + a.slicerName(req.Slicer)
	case protocol.KindOpenFolder:
		if req.Pack != nil && req.Pack.Name != "" {
			return plaintext.Line(req.Pack.Name) + "'s folder", ""
		}
		return last(req.Path), ""
	case protocol.KindShowFile, protocol.KindShowPrint:
		return last(req.Path) + "'s folder", ""
	case protocol.KindOpenDocument:
		return last(req.Path), ""
	case protocol.KindOpenDownloads:
		return "the download folder", ""
	}
	return "What was asked for", ""
}

// itOpens is the end of the dialog's promise.
func (a *App) itOpens(req protocol.Request) string {
	if req.Kind == protocol.KindOpenModels {
		return "they open"
	}
	return "it opens"
}

// slicerName is the name of the slicer a request names, as this helper
// knows it.
func (a *App) slicerName(id string) string {
	for _, s := range a.slicerList() {
		if s.ID == id {
			return s.Name
		}
	}
	return "the slicer"
}

// clipDetail keeps a failure's detail to a notification's length.
func clipDetail(detail string) string {
	detail = plaintext.Line(detail)
	if len(detail) > 200 {
		return detail[:200] + "…"
	}
	return detail
}
