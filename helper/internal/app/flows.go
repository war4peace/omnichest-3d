package app

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"time"

	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/library"
	"omnichest3d/helper/internal/plaintext"
	"omnichest3d/helper/internal/protocol"
	"omnichest3d/helper/internal/slicers"
	"omnichest3d/helper/internal/winpath"
)

const (
	askTimeout     = 20 * time.Second
	searchTimeout  = 30 * time.Second
	pairingTimeout = 11 * time.Minute
)

// askServer asks for the server's address and checks it answers. It
// returns true once an address is saved.
func (a *App) askServer() bool {
	current := a.config().Server
	for {
		// One short line, deliberately: zenity's entry dialog has a
		// fixed-width, single-line label on Windows, so anything longer
		// is silently cut off (the pairing dialog learned this the hard
		// way). Longer explanations belong in a message box.
		typed, ok := a.ask.Entry("Server address, e.g. 192.168.1.10:9791", current)
		if !ok {
			return false // cancelled
		}
		address, err := protocol.NormalizeServer(typed)
		if err != nil {
			a.ask.Warning(err.Error())
			current = typed
			continue
		}
		client, err := protocol.New(address, "")
		if err == nil {
			ctx, cancel := context.WithTimeout(context.Background(), askTimeout)
			err = client.Hello(ctx)
			cancel()
		}
		if err != nil {
			text := "That server could not be reached:\n\n" + err.Error()
			if a.platform.CannotReach != "" {
				text += "\n\n" + a.platform.CannotReach
			}
			a.ask.Warning(text)
			current = typed
			continue
		}
		a.saveConfig(func(c *config.Config) { c.Server = address })
		a.log.Info("server address set", "server", address)
		return true
	}
}

// changeServer points the helper at another address, keeping the key
// only if the person says it is the same server.
//
// ASKED, NOT GUESSED. The key used to be sent to whatever address was
// typed next: a different OmniChest 3D - a dev server, or a typo onto a
// neighbour's - answered the API's own JSON 401, KeyRejected threw the
// key away, and going back to the first server then needed a fresh
// pairing, with the old computer still listed there and never revoked.
// Nothing about an address says whether it is the same machine, and the
// person typing it knows.
//
// Pairing with a different server takes this computer off the one that
// issued its key first: see leaveKeyServer.
func (a *App) changeServer() {
	before := a.config()
	if !a.askServer() || a.config().Server == before.Server {
		return
	}
	now := a.config().Server
	if a.store.Key() == "" {
		a.dialog(a.pair)
		return
	}
	if !a.ask.Question(
		"Is this the same OmniChest 3D at a new address?\n\n" +
			"OK keeps this computer's pairing.\n" +
			"Cancel pairs with the server at " + now + " instead.",
	) {
		a.leaveKeyServer(before)
		a.pair()
		return
	}
	// The same server, so the key travels with the address.
	a.saveConfig(func(c *config.Config) { c.KeyServer = now })
	a.rebuildClient()
	client := a.currentClient()
	if client == nil || !client.HasKey() {
		a.dialog(a.pair)
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), askTimeout)
	defer cancel()
	if _, err := client.WhoAmI(ctx); err != nil {
		// It was not the same server after all, or it cannot be
		// reached. The key stays where it was, pointing at the address
		// that issued it, so going back costs nothing - unless the
		// person pairs with this one now, which is pairing with a
		// different server like the Cancel above.
		a.saveConfig(func(c *config.Config) { c.KeyServer = before.KeyServer })
		a.rebuildClient()
		if a.ask.Question("This computer is not paired with that server.\n\nPair it now?") {
			a.leaveKeyServer(before)
			a.pair()
		}
		return
	}
	a.refreshWhoAmI()
}

// leaveKeyServer takes this computer off the server that issued its key,
// and forgets the key, before it is paired with a different server,
// first and silently. Without it, the old server would keep the computer
// on Computers with a key that still works, and the helper would have
// thrown away the one thing that could revoke it. `before` is the config
// from before the address changed, whose key server is the one asked
// (RevokeKey).
//
// Not reached, it says so in the uninstall's words. The key is forgotten
// either way: the person has chosen the other server.
func (a *App) leaveKeyServer(before config.Config) {
	left := RevokeKey(before, a.store.Key(), RevokeWait)
	switch {
	case left.Asked && left.Err == nil:
		a.log.Info("this computer was revoked on the server it left", "server", left.Server)
	case left.StillListed():
		a.log.Warn("this computer could not be revoked on the server it left",
			"server", left.Server, "error", left.Err)
		a.ask.Warning("The server at " + left.Server + " could not be reached, so this computer " +
			"is still listed there. Revoke it on the Computers page.")
	case left.Asked:
		a.log.Info("the server this computer left no longer accepted its key",
			"server", left.Server, "error", left.Err)
	}
	if err := a.write(a.store.ClearKey); err != nil && !errors.Is(err, errEnded) {
		a.log.Error("the key could not be removed", "error", err)
	}
	a.rebuildClient()
	a.printers.Nudge()
	a.setState(desktop.IconAttention, "Not paired")
}

// pair runs the pairing: the helper shows a code, the user types it on
// the Computers page, and the key arrives here by itself.
func (a *App) pair() {
	if a.config().Server == "" && !a.askServer() {
		return
	}
	client := a.currentClient()
	if client == nil {
		return
	}
	name, _ := os.Hostname()
	if name == "" {
		name = a.platform.UnnamedComputer
	}
	// Not deferred: the waiting outlives this function, so the goroutine
	// below owns the cancel. Every early return before it starts cancels
	// by hand.
	ctx, cancel := context.WithTimeout(context.Background(), pairingTimeout)

	pairing, err := client.WithKey("").StartPairing(ctx, name)
	if err != nil {
		cancel()
		a.ask.Warning("Pairing could not be started:\n\n" + err.Error())
		return
	}
	a.log.Info("pairing started", "computer", name)

	// The page the code is typed on, opened here so the user does not
	// have to find it.
	if err := a.desk.OpenURL(client.ComputersURL()); err != nil {
		a.log.Warn("could not open the Computers page", "error", err)
	}

	a.setPairingCode(pairing.UserCode)
	a.Notify(Title, "Type this code on the Computers page: "+pairing.UserCode)

	// A message box that closes when this context is cancelled
	// (desktop.Dialogs.InfoUntil), which is how it disappears by itself
	// the moment the key arrives.
	pollCtx, stopPolling := context.WithCancel(ctx)
	a.setStopPairing(stopPolling)
	dialogCtx, closeDialog := context.WithCancel(ctx)
	defer closeDialog()

	// The waiting is OWNED BY THIS GOROUTINE, and pair() returns as soon
	// as the box closes. It used to block here until the key arrived, the
	// code expired (ten minutes) or "Stop pairing" was clicked - and
	// pair() runs on the single runUI goroutine, so "Library folder…",
	// "Change server address…" and "Add a slicer…" did nothing visible for
	// as long as a code was pending, then all opened at once when it
	// ended. The dialog itself already says closing it does not stop
	// pairing; now that is true of the whole helper rather than of the
	// code alone.
	//
	// It keeps its own cancel and its own cleanup, since nothing waits
	// for it any more: the code leaves the menu and "Stop pairing" is
	// withdrawn when the poll ends, however it ends.
	go func() {
		defer closeDialog()
		defer cancel()
		defer a.setPairingCode("")
		defer a.setStopPairing(nil)
		defer stopPolling()
		paid, err := a.awaitKey(pollCtx, client, pairing)
		switch {
		case paid != nil:
			// Saving the key shows no window, so it happens HERE rather
			// than in the dialog queue, where a queue that is full
			// would drop it and lose a pairing the server has already
			// granted. Only the question that opens a window is queued.
			a.paired(*paid)
			a.dialog(a.chooseEveryLibrary)
		case err != nil:
			a.dialog(func() { a.ask.Warning(err.Error()) })
		}
	}()

	message := fmt.Sprintf(
		"Type this code on the Computers page:\n\n        %s\n\nThe page is open in your browser:\n%s\n\n"+
			"The code is good for ten minutes, and this window closes by itself once this computer is paired.\n\n"+
			"Closing it does not stop pairing: the code stays in the helper's menu, %s.",
		pairing.UserCode, client.ComputersURL(), a.platform.TrayPlace)
	a.ask.InfoUntil(dialogCtx, message)
	// Hiding the window is not cancelling: the code is in the menu, the
	// helper keeps waiting for it, and the menu is usable meanwhile.
	// Only the menu's "Stop pairing" and the ten minutes end it.
}

// awaitKey polls until the pairing is approved, expires, or is stopped.
func (a *App) awaitKey(ctx context.Context, client *protocol.Client, pairing protocol.Pairing) (*protocol.Paired, error) {
	interval := time.Duration(pairing.Interval) * time.Second
	if interval < time.Second {
		interval = 2 * time.Second
	}
	deadline := time.Now().Add(time.Duration(pairing.ExpiresIn) * time.Second)
	for time.Now().Before(deadline) {
		select {
		case <-time.After(interval):
		case <-ctx.Done():
			return nil, nil
		}
		paid, err := client.WithKey("").PollPairing(ctx, pairing.DeviceCode)
		switch {
		case errors.Is(err, protocol.ErrPairingGone):
			return nil, errors.New("That pairing expired before it was approved. Try again.")
		case errors.Is(err, context.Canceled):
			return nil, nil
		case err != nil:
			a.log.Warn("a pairing poll failed", "error", err)
		case paid != nil:
			return paid, nil
		}
	}
	return nil, errors.New("That code expired. Try again from the helper's menu.")
}

func (a *App) paired(paid protocol.Paired) {
	// Cleaned before anything shows or saves them: the account name goes
	// into config.json and the tooltip, and a NUL in it used to crash the
	// helper at every start.
	paid.User.DisplayName = plaintext.Line(paid.User.DisplayName)
	paid.Computer.Name = plaintext.Line(paid.Computer.Name)
	if err := a.write(func() error { return a.store.SetKey(paid.APIKey) }); err != nil {
		if errors.Is(err, errEnded) {
			return
		}
		a.log.Error("the key could not be saved", "error", err)
		// Queued, because this runs on the pairing goroutine and not on the
		// one that owns windows. The log has it either way.
		a.dialog(func() {
			a.ask.Warning("The key could not be saved:\n\n" + err.Error())
		})
		return
	}
	a.saveConfig(func(c *config.Config) {
		c.ComputerID = paid.Computer.ID
		c.ComputerName = paid.Computer.Name
		c.Account = paid.User.DisplayName
		// Which server granted it. Written with the key, in the same breath,
		// because that is the only moment the answer is known for certain.
		c.KeyServer = c.Server
	})
	a.log.Info("paired", "computer", paid.Computer.Name, "account", paid.User.DisplayName)
	a.setState(desktop.IconNormal, "Connected as "+paid.User.DisplayName)
	a.Notify(Title, fmt.Sprintf("Paired with %s's account as %s.", paid.User.DisplayName, paid.Computer.Name))
	a.refreshWhoAmI()
}

// refreshWhoAmI asks the server who this computer is, which also brings
// the library root and the helper version it ships.
func (a *App) refreshWhoAmI() {
	client := a.currentClient()
	if client == nil || !client.HasKey() {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), askTimeout)
	defer cancel()
	who, err := client.WhoAmI(ctx)
	if err != nil {
		a.log.Warn("whoami failed", "error", err)
		return
	}
	// Cleaned for the reason paired gives, before the menu or
	// config.json sees them.
	who.Computer.Name = plaintext.Line(who.Computer.Name)
	who.User.DisplayName = plaintext.Line(who.User.DisplayName)
	a.mu.Lock()
	a.who = who
	a.mu.Unlock()
	a.heardFolders(who.Server.Downloads, who.Server.Prints)
	if who.Computer.Name != "" {
		a.saveConfig(func(c *config.Config) {
			c.ComputerName = who.Computer.Name
			c.Account = who.User.DisplayName
		})
	}
	// The build whoami offers marks the icon before the first wait does.
	a.refreshTray()
	a.announceUpdate()
}

// chooseEveryLibrary finds or asks for the folder of each of the server's
// libraries in turn, once a computer is paired. A library this computer
// should not have can be cancelled, and chosen later from the menu.
func (a *App) chooseEveryLibrary() {
	for _, l := range a.serverLibraries() {
		a.chooseLibrary(l.Root, false)
	}
}

// chooseLibrary finds the folder this computer sees the server's library
// at `root` in, or asks for it. `ask` is true when the user asked from the
// menu, in which case the picker opens even if nothing was found. The
// menu's one line before the server has named its libraries has no root: a
// server no longer answers for its default library without one. The root
// of the server's download folder, or of a print folder, finds or asks for
// that folder the same way, in its own words (folders.go).
func (a *App) chooseLibrary(serverRoot string, ask bool) {
	a.findLibrary(serverRoot, ask, "")
}

// findLibrary is chooseLibrary, with `opened` the share the person just
// had the desktop open for it, so *Open the share* is offered once.
func (a *App) findLibrary(serverRoot string, ask bool, opened string) {
	client := a.currentClient()
	if client == nil || !client.HasKey() {
		if ask {
			a.ask.Warning("Pair this computer first.")
		}
		return
	}
	if serverRoot == "" {
		if ask {
			a.ask.Warning("The server has not named its libraries yet. Try again once the helper is connected.")
		}
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), searchTimeout+askTimeout)
	defer cancel()
	samples, err := a.samplesOf(ctx, client, serverRoot)
	if err != nil {
		a.log.Warn("the library samples could not be read", "server_root", serverRoot, "error", err)
		a.ask.Warning("The server's " + a.wordsFor(serverRoot, "").Kind + " could not be read:\n\n" + err.Error())
		return
	}
	root, label := samples.LibraryRoot, samples.Label
	words := a.wordsFor(root, label)
	a.log.Info("looking for the "+words.The, "server_root", root, "label", label, "samples", len(samples.Samples))

	// The share the server says it is on: Windows tries it after its
	// mapped drives, where the person reaches its host already or has said
	// to look there, and Linux and a Mac offer to open it below.
	address := a.serverShare(root)
	try, unasked := a.shareToTry(address)
	searchCtx, stopSearch := context.WithTimeout(ctx, searchTimeout)
	found := a.desk.SearchLibrary(searchCtx, root, try, samples.Samples)
	stopSearch()
	if found == nil && unasked {
		// Not on the mapped drives: asked once, only now, before Windows
		// signs in to that host.
		switch a.askToLook(words.The, address) {
		case desktop.Yes:
			lookCtx, stopLooking := context.WithTimeout(context.Background(), searchTimeout)
			found = a.desk.SearchLibrary(lookCtx, root, address, samples.Samples)
			stopLooking()
		case desktop.No:
			// On to the folder picker, as with no share named.
		default:
			return
		}
	}

	if found != nil {
		message := fmt.Sprintf(
			"This computer seems to see the server's %s\n\n    %s\n\nat\n\n    %s\n\n"+
				"(%d of %d %s were there.)\n\n"+
				"Use this folder?\n\nYes - use it.\nNo - choose a different folder.\nCancel - not now.",
			words.The, root, found.Path, found.Found, found.Of, words.Samples)
		switch a.ask.YesNoCancel(message) {
		case desktop.Yes:
			a.useFolder(root, label, *found)
			return
		case desktop.No:
			// fall through to the picker
		default:
			return
		}
	}

	start := ""
	if l, ok := a.folderFor(root); ok {
		start = l.Path
	}
	chooseThe := "Choose the folder where this computer sees the server's " + words.The + "\n\n    " + root + "\n\n"
	switch {
	case len(samples.Samples) == 0 && words.Empty != "":
		// An empty folder has nothing to be found by, so no share was
		// looked in, and none is said to lack it.
		if !a.ask.Question(chooseThe + words.Empty + "\n\n" +
			"OK opens the folder picker.") {
			return
		}
	case found == nil && opened != "":
		// The share is open, and the library was not in it.
		if !a.ask.Question(chooseThe + "The share " + opened + " is open, but " + words.None +
			".\n\nFor example " + a.platform.FolderExample + ".\n\nOK opens the folder picker.") {
			return
		}
	case found == nil && a.platform.OpensShares && address != "":
		// Open the share: the desktop opens it with its own sign-in, and the
		// search runs again.
		switch a.ask.Ask(chooseThe+"None of the shares this computer has open holds it. The server says it is on "+
			address+".\n\n"+
			"Open the share - the desktop opens it, and asks for a password if it needs one.\n"+
			"Choose the folder - pick it by hand.\n"+
			"Cancel - not now.",
			openShareButton, chooseFolderButton, cancelButton) {
		case desktop.Yes:
			if _, ok := a.openShare(address); !ok {
				a.Notify(Title, "The share "+address+" did not open. "+words.Line+" to try again.")
				return
			}
			a.findLibrary(serverRoot, ask, address)
			return
		case desktop.No:
			// Straight to the picker: the person chose it.
		default:
			return
		}
	default:
		// A message box first, because a file dialog has nowhere to put a
		// sentence and its title bar would cut a long path off. What to do so
		// it is found next time, where the desktop has something to say about
		// that (on Linux: open the share first).
		notFound := ""
		if found == nil && a.platform.NotFound != "" {
			notFound = a.platform.NotFound + "\n\n"
		}
		if !a.ask.Question(chooseThe + notFound + "For example " + a.platform.FolderExample + ".\n\n" +
			"OK opens the folder picker.") {
			return
		}
	}
	picked, ok := a.ask.ChooseFolder(words.Picker, start)
	if !ok {
		return
	}
	checkCtx, stopCheck := context.WithTimeout(context.Background(), searchTimeout)
	match := a.desk.CheckLibrary(checkCtx, picked, samples.Samples)
	stopCheck()
	if match.Found == 0 && match.Of > 0 {
		if !a.ask.Question(fmt.Sprintf(
			"None of the %d %s is in\n\n    %s\n\n"+
				"Use it anyway?\n\nOK - use it.\nCancel - leave the folder unset.", match.Of, words.Wanted, match.Path)) {
			return
		}
	}
	a.useFolder(root, label, match)
}

// useFolder keeps a folder the person confirmed or chose, a library's,
// the download folder's or a print folder's.
func (a *App) useFolder(serverRoot, label string, match library.Match) {
	if a.kindOf(serverRoot) != aLibrary {
		a.useShownFolder(serverRoot, label, match)
		return
	}
	a.keepFolder(config.Library{ServerRoot: serverRoot, Label: label, Path: match.Path, UNC: match.UNC})
	a.log.Info("library folder set", "server_root", serverRoot, "label", label, "path", match.Path, "unc", match.UNC)
	a.Notify(Title, "Models will open from "+match.Local()+".")
	a.setState(desktop.IconNormal, a.connectedLine())
}

func (a *App) connectedLine() string {
	if account := a.config().Account; account != "" {
		return "Connected as " + account
	}
	return "Connected"
}

// --- slicers -------------------------------------------------------------

// rescanSlicers looks for the slicers again: on Windows, through the
// registry and the Store.
func (a *App) rescanSlicers(tell bool) {
	found, skipped := a.desk.FindSlicers()
	// Whatever looked like a slicer and was passed over, with the reason,
	// so a slicer that does not appear explains itself in the log folder.
	for _, s := range skipped {
		a.log.Info("passed over", "slicer", s.Recipe, "where", s.Where, "why", s.Why)
	}
	for _, f := range found {
		a.log.Info("found", "slicer", f.Name, "version", f.Version, "form", f.Form, "program", f.Program, "app_id", f.AppID, "from", f.From)
	}
	cfg := a.config()
	list := slicers.Active(found, cfg.Slicers)
	a.mu.Lock()
	a.found, a.list = found, list
	a.mu.Unlock()
	names := make([]string, 0, len(list))
	for _, s := range list {
		if s.Enabled {
			names = append(names, s.Label())
		}
	}
	a.log.Info("slicers found", "count", len(list), "reported", names)
	a.loop.Nudge()
	if tell {
		if len(names) == 0 {
			a.Notify(Title, "No slicers were found on this computer. Add one from the helper's menu.")
		} else {
			a.Notify(Title, "Slicers found: "+listOf(names))
		}
	}
}

// listOf joins names for a sentence: with commas, or with semicolons
// when a name holds a comma itself, as a Linux slicer's does
// ("PrusaSlicer 2.9.7, Flathub").
func listOf(names []string) string {
	for _, name := range names {
		if strings.Contains(name, ",") {
			return strings.Join(names, "; ")
		}
	}
	return strings.Join(names, ", ")
}

// refreshList rebuilds the list from what was found and the settings.
func (a *App) refreshList() {
	cfg := a.config()
	a.mu.Lock()
	a.list = slicers.Active(a.found, cfg.Slicers)
	a.mu.Unlock()
	a.loop.Nudge()
}

// addCustomSlicer asks for a program this helper does not know about.
func (a *App) addCustomSlicer() {
	program, ok := a.ask.ChooseProgram("Choose a slicer's program")
	if !ok {
		return
	}
	// Windows' dialog filters for *.exe, but a typed name walks past it;
	// on Linux an AppImage a browser saved is not allowed to run until its
	// Properties say so. Said before any more is asked.
	if !a.desk.IsProgram(program) {
		a.Notify(Title, winpath.Base(program)+" "+a.platform.NotAProgram+", so it was not added.")
		return
	}
	name, ok := a.ask.Entry("What is this slicer called?", a.desk.ProgramName(program))
	if !ok || strings.TrimSpace(name) == "" {
		return
	}
	const fdmLabel, resinLabel = "FDM (filament)", "Resin"
	technology, ok := a.ask.List("What does it slice for?", []string{fdmLabel, resinLabel}, fdmLabel)
	if !ok {
		return
	}
	kind := slicers.FDM
	if technology == resinLabel {
		kind = slicers.Resin
	}
	formats, ok := a.ask.ListMultiple("Which files should it be offered for?",
		[]string{"stl", "3mf", "obj", "step", "stp", "amf", "lys", "chitubox"}, slicers.FormatsFor(kind))
	if !ok || len(formats) == 0 {
		return
	}
	custom := slicers.NewCustom(name, program, kind, formats, a.config().Slicers.Custom)
	a.saveConfig(func(c *config.Config) {
		c.Slicers.Custom = append(c.Slicers.Custom, custom)
	})
	a.refreshList()
	a.log.Info("a slicer was added by hand", "id", custom.ID, "program", program)
	a.Notify(Title, custom.Name+" was added.")
}
