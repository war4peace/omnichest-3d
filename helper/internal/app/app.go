// Package app is the helper itself: the tray icon, the dialogs, and the
// wiring that keeps them, the relay and the settings in step
// (architecture.md, "The helper"). It talks to the computer only through
// desktop.Desktop, so it builds on every platform and is driven in tests by
// a fake one; guard's TestTheProgramLogicTalksToNoPlatform keeps it that
// way.
package app

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"syscall"
	"time"

	"omnichest3d/helper/internal/activity"
	"omnichest3d/helper/internal/buildinfo"
	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/desktop"
	"omnichest3d/helper/internal/install"
	"omnichest3d/helper/internal/opener"
	"omnichest3d/helper/internal/printers"
	"omnichest3d/helper/internal/protocol"
	"omnichest3d/helper/internal/relay"
	"omnichest3d/helper/internal/slicers"
)

// Title is the program's name, as the desktop and the user see it.
const Title = "OmniChest 3D helper"

// UninstallArg is what starts the helper to remove itself: what Settings
// › Apps runs on Windows, and "Remove from this computer…" elsewhere.
const UninstallArg = "--uninstall"

// App holds everything the tray shows and the relay needs.
type App struct {
	store *config.Store
	log   *slog.Logger
	// desk is the computer; tray, ask and platform are its parts, asked
	// for once.
	desk     desktop.Desktop
	tray     desktop.Tray
	ask      desktop.Dialogs
	platform desktop.Platform
	loop     *relay.Loop
	opener   *opener.Opener
	printers *printers.Watch
	// activity is what the server is doing.
	activity *activity.Watch
	ui       chan func()
	// offer is the Open the share dialog for a request, one at a time
	// (share.go).
	offer shareOffer

	mu     sync.Mutex
	cfg    config.Config
	client *protocol.Client
	found  []slicers.Found
	list   []slicers.Slicer
	who    protocol.WhoAmI
	state  trayState
	// server is the server's libraries as the last answered wait listed
	// them.
	server []protocol.ServerLibrary
	// downloads is the server's download folder as it was last named, nil
	// for an account that is no admin's, and prints are its print folders;
	// looked is when this helper last looked here for each of them, by its
	// root (folders.go).
	downloads *protocol.Downloads
	prints    []protocol.ServerLibrary
	looked    map[string]time.Time
	// tested are the slicers ticked as tested on the Computers page, as the last
	// wait said; nil until one has.
	tested map[string]bool
	// running is the stamp of what was running that the last wait
	// answered, sent back with the next.
	running string
	// offered is the helper the server offered with the last wait that
	// said, newer than whoami's at the start once the server is rebuilt;
	// nil until a wait has said.
	offered *protocol.Shipped
	// pairingCode is the code being waited on, shown in the menu so it
	// survives the window being hidden, and stopPairing ends that wait.
	pairingCode string
	stopPairing context.CancelFunc
	// refusalSaid is whether the notification that this computer seems to
	// refuse the helper the network was shown since the server last
	// answered (Unreachable).
	refusalSaid bool
	// ended is set as Run returns, and writes counts the settings writes
	// under way: none starts once the helper has ended (write).
	ended  bool
	writes sync.WaitGroup
	// saving is held by one settings save at a time, from the change to
	// the end of its write (saveSettings): the file is written in the
	// order the settings changed.
	saving sync.Mutex
}

type trayState struct {
	icon desktop.Icon
	line string
}

// Run sets the helper going on `desk` and returns when the user quits. It
// must be called from the goroutine that holds the main thread, because
// on Windows the tray window belongs to the thread that created it.
func Run(store *config.Store, logger *slog.Logger, desk desktop.Desktop) error {
	a := &App{
		store:    store,
		log:      logger,
		desk:     desk,
		tray:     desk.Tray(),
		ask:      desk.Dialogs(),
		platform: desk.Platform(),
		// One deep, not eight: a person who clicks three menu items while a
		// dialog is open means to open the last one, not to be asked three
		// questions in a row when they finish with the first. The balloon
		// says so at the second click instead of at the ninth.
		ui:     make(chan func(), 1),
		state:  trayState{desktop.IconAttention, "Starting…"},
		looked: map[string]time.Time{},
	}
	cfg, err := store.Load()
	if err != nil {
		a.log.Error("the settings could not be read", "error", err)
	}
	a.cfg = cfg
	a.desk.SetBringToFront(cfg.BringsToFront())
	a.rebuildClient()
	forgetCutDownloads(store.Dir(), a.log)

	a.opener = &opener.Opener{
		Slicers:   a.slicerList,
		Libraries: a.libraries,
		Downloads: a.downloadsFolder,
		Prints:    a.printFolders,
		Files:     a.desk,
		Launcher:  a.desk,
		Notifier:  a,
		Paths:     a.desk.Paths(),
		// "Opening <pack> in Explorer." on Windows.
		FileManager: a.platform.FileManager,
		NotAProgram: a.platform.NotAProgram,
	}
	// The opener, and Open the share for a library whose share is closed.
	a.loop = relay.New(a.currentClient, a.state_, requests{a}, a)
	a.printers = printers.New(a.currentClient, a.log)
	a.printers.OnAnswer = a.refreshTray
	a.activity = activity.New(a.currentClient, a.log)
	a.activity.OnAnswer = a.activityAnswered
	// Once the relay and the watches exist: it saves, and saving nudges
	// all three. Before them, a key from before key_server crashed the
	// helper at every start, on the relay's nil Nudge; only the activity
	// watch had been guarded against it.
	a.stampKeyServer()

	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	go a.runUI(ctx)
	go a.loop.Run(ctx)
	go a.printers.Run(ctx)
	go a.activity.Run(ctx)
	go func() {
		<-a.tray.Quitting()
		stop()
	}()

	stopListening, err := a.desk.ListenForQuit(func() {
		a.log.Info("the helper was asked to quit")
		a.tray.Quit()
	})
	if err != nil {
		a.log.Warn("could not listen for an update's quit signal", "error", err)
	}
	defer stopListening()

	a.rescanSlicers(false)
	go a.start()
	ran := a.tray.Run(Title, a.menu, func() { a.openComputers() })
	a.end()
	return ran
}

// errEnded is a settings write refused because the helper has ended.
var errEnded = errors.New("the helper has ended")

// write makes `w`, a write to the settings folder, unless the helper has
// ended. An answer from the server can arrive after the person quit,
// whoami's or a wait's, and the goroutine that asked would save it while
// main returns, which ends the process in the middle of the write and
// leaves its temporary file in the folder (config.go's writeFile). Such
// an answer is asked for again at the next start.
func (a *App) write(w func() error) error {
	a.mu.Lock()
	if a.ended {
		a.mu.Unlock()
		return errEnded
	}
	a.writes.Add(1)
	a.mu.Unlock()
	defer a.writes.Done()
	return w()
}

// end refuses every settings write from now on, and waits for the one
// under way.
func (a *App) end() {
	a.mu.Lock()
	a.ended = true
	a.mu.Unlock()
	a.writes.Wait()
}

// start does the first-run steps, off the tray's thread.
func (a *App) start() {
	cfg := a.config()
	switch {
	case cfg.Server == "":
		a.setState(desktop.IconAttention, "Not set up yet")
		a.dialog(func() {
			if a.askServer() {
				a.pair()
			}
		})
	case a.store.Key() == "":
		a.setState(desktop.IconAttention, "Not paired")
		a.dialog(a.pair)
	default:
		a.setState(desktop.IconNormal, "Connecting…")
		a.refreshWhoAmI()
	}
}

// --- state ---------------------------------------------------------------

func (a *App) config() config.Config {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.cfg
}

// saveSettings makes `change` to the settings and saves them, unless
// `change` says it changed nothing; whether it did. Every change to the
// settings is made here: the change, the copy and the write are one
// step under `saving`, so two saves on two goroutines reach the file in
// the order they changed the settings. A change copied and let go
// before its write could reach the file after a later one, and
// config.json then kept the older copy while memory held the newer: a
// library's folder lost so is asked for again at the next start, and an
// update or a failure told is told twice. Once the helper has ended,
// nothing is changed or saved (write).
//
// Not a lock in write itself, which the update's download goes through
// for as long as it takes (updateItself): every save would wait for it.
func (a *App) saveSettings(change func(*config.Config) bool) (bool, error) {
	a.saving.Lock()
	defer a.saving.Unlock()
	changed := false
	err := a.write(func() error {
		a.mu.Lock()
		changed = change(&a.cfg)
		cfg := a.cfg
		a.mu.Unlock()
		if !changed {
			return nil
		}
		return a.store.Save(cfg)
	})
	return changed, err
}

// saveConfig saves a change the person made, or one that changes the
// server, the key or the libraries, and lets every part that asks the
// server know.
func (a *App) saveConfig(change func(*config.Config)) {
	_, err := a.saveSettings(func(c *config.Config) bool {
		change(c)
		return true
	})
	if err != nil && !errors.Is(err, errEnded) {
		a.log.Error("the settings could not be saved", "error", err)
		a.Notify(Title, "The helper could not save its settings: "+err.Error())
	}
	a.rebuildClient()
	a.loop.Nudge()
	a.printers.Nudge()
	a.activity.Nudge()
}

// rebuildClient makes a client for the server and key as they are now.
// stampKeyServer records which server a key that predates `key_server`
// belongs to: the one in the file, since that is the only one it can
// have been paired with. Done once at startup, so an upgrade keeps its
// pairing instead of being asked to pair again.
func (a *App) stampKeyServer() {
	cfg := a.config()
	if a.store.Key() == "" || cfg.Server == "" || cfg.KeyServer != "" {
		return
	}
	a.saveConfig(func(c *config.Config) { c.KeyServer = c.Server })
}

func (a *App) rebuildClient() {
	cfg := a.config()
	// A key goes only to the server that issued it (config.KeyFor). An
	// empty KeyServer is a config written before this existed;
	// stampKeyServer settles that at startup, so by the time the addresses
	// can differ here they mean what they say.
	key := config.KeyFor(cfg, a.store.Key())
	if key == "" && a.store.Key() != "" {
		a.log.Info("the saved key was issued by another server; not sending it",
			"server", cfg.Server, "key_server", cfg.KeyServer)
	}
	var client *protocol.Client
	if cfg.Server != "" {
		built, err := protocol.New(cfg.Server, key)
		if err != nil {
			a.log.Error("the saved server address is not usable", "error", err)
		} else {
			client = built
		}
	}
	a.mu.Lock()
	a.client = client
	a.mu.Unlock()
}

func (a *App) currentClient() *protocol.Client {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.client
}

func (a *App) slicerList() []slicers.Slicer {
	a.mu.Lock()
	defer a.mu.Unlock()
	return append([]slicers.Slicer{}, a.list...)
}

// libraries is a folder for each server library this computer has one
// for, for the opener.
func (a *App) libraries() []opener.Library {
	var list []opener.Library
	for _, l := range a.config().Mapped() {
		list = append(list, a.openerLibrary(l))
	}
	return list
}

func (a *App) openerLibrary(l config.Library) opener.Library {
	library := opener.Library{ServerRoot: l.ServerRoot, Local: l.Local()}
	// The share it is on, where the desktop can open it again: a request
	// finding it closed is answered share_closed, and the person is
	// offered Open the share.
	if a.platform.OpensShares {
		library.Share, _ = a.desk.ShareOf(library.Local)
	}
	return library
}

// downloadsFolder is this computer's folder for the server's download
// folder, for the opener.
func (a *App) downloadsFolder() (opener.Library, bool) {
	cfg := a.config()
	if cfg.Downloads == nil {
		return opener.Library{}, false
	}
	l, ok := cfg.DownloadsFor(cfg.Downloads.ServerRoot)
	if !ok {
		return opener.Library{}, false
	}
	return a.openerLibrary(l), true
}

// printFolders is a folder for each of the server's print folders this
// computer has one for, for the opener.
func (a *App) printFolders() []opener.Library {
	var list []opener.Library
	for _, l := range a.config().Prints {
		if l.Local() != "" {
			folder := a.openerLibrary(l)
			folder.Called = "the print folder"
			list = append(list, folder)
		}
	}
	return list
}

// testedSlicers are the slicers ticked as tested, as the last wait said;
// nil until one has.
func (a *App) testedSlicers() map[string]bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.tested == nil {
		return nil
	}
	tested := make(map[string]bool, len(a.tested))
	for id := range a.tested {
		tested[id] = true
	}
	return tested
}

// serverLibraries are the server's libraries as last heard: from the last
// wait, or from whoami before the first one answered.
func (a *App) serverLibraries() []protocol.ServerLibrary {
	a.mu.Lock()
	defer a.mu.Unlock()
	if len(a.server) > 0 {
		return append([]protocol.ServerLibrary{}, a.server...)
	}
	return a.who.Libraries()
}

// state_ is what every wait tells the server about this computer: its
// slicers, every library and print folder it has a folder for, and the
// download folder when it has one for that.
func (a *App) state_() protocol.State {
	cfg := a.config()
	var roots []protocol.LibraryInfo
	for _, l := range cfg.Mapped() {
		value := l.ServerRoot
		roots = append(roots, protocol.LibraryInfo{Root: &value})
	}
	var downloads *protocol.LibraryInfo
	if folder, ok := a.downloadsFolder(); ok {
		downloads = &protocol.LibraryInfo{Root: &folder.ServerRoot}
	}
	var prints []protocol.LibraryInfo
	for _, l := range a.printFolders() {
		value := l.ServerRoot
		prints = append(prints, protocol.LibraryInfo{Root: &value})
	}
	var reported []protocol.SlicerInfo
	for _, s := range a.slicerList() {
		if !s.Enabled || s.Program == "" {
			continue
		}
		technologies := s.Technologies
		if len(technologies) == 0 {
			technologies = []string{slicers.FDM}
		}
		formats, more := protocol.PlainFormats(s.Formats)
		reported = append(reported, protocol.SlicerInfo{
			ID: s.ID, Name: s.Name, Version: s.Version,
			Technologies: technologies, Formats: formats, MoreFormats: more,
		})
	}
	return protocol.State{
		Helper: protocol.HelperInfo{
			Version:  buildinfo.Version,
			Platform: a.platform.Name,
			BuiltAt:  buildinfo.BuildTime,
			// The one list, beside the code that handles each kind.
			Kinds: opener.Kinds,
		},
		Slicers:   reported,
		Libraries: roots,
		Downloads: downloads,
		Prints:    prints,
		Activity:  a.runningStamp(),
	}
}

// runningStamp is what was running when the last wait answered.
func (a *App) runningStamp() string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.running
}

func (a *App) setState(icon desktop.Icon, line string) {
	a.mu.Lock()
	a.state = trayState{icon, line}
	a.mu.Unlock()
	a.refreshTray()
}

// refreshTray draws the icon and its tooltip from how the helper is
// connected, what the server is doing and whether it offers a newer
// helper; trayLook, in menu.go, decides.
func (a *App) refreshTray() {
	state := a.trayState()
	var now protocol.Activity
	if a.activity != nil {
		now = a.activity.Current()
	}
	var prints []protocol.Printer
	if a.printers != nil {
		prints = a.printers.Current()
	}
	icon, tip := trayLook(state.icon, Title+": "+state.line, now, prints, time.Now(), a.updateAvailable())
	a.tray.SetState(icon, tip)
}

// activityAnswered is called after every ask of what the server is
// doing: the icon and the tooltip follow it, and a failure this computer
// has not been told about is told once, a notification that opens the
// failed task's page when clicked. So is a warning marked to be told,
// opening its page when it has one this account can open, and a notice,
// such as a library that is ready. Only a real answer can say a failure
// or a warning is over: a server that did not answer has not.
func (a *App) activityAnswered(now protocol.Activity, ok bool) {
	a.refreshTray()
	if !ok {
		return
	}
	cfg := a.config()
	news, keepFailures := activity.News(cfg.SeenFailures, now)
	warnings, keepWarnings := activity.WarningNews(cfg.SeenWarnings, now)
	notices, keepNotices := activity.NoticeNews(cfg.SeenNotices, now)
	a.rememberTold(keepFailures, keepWarnings, keepNotices)
	for _, failed := range news {
		page := failed.Page
		a.log.Warn("a task on the server failed", "task", activity.FailedLine(failed))
		a.tray.NotifyThen(Title, activity.Notice(failed), func() { a.openTaskPage(page) })
	}
	for _, warning := range warnings {
		page, line := warning.Page, activity.WarningLine(warning, time.Now())
		a.log.Warn("the server has a warning", "warning", line)
		if page == "" {
			a.Notify(Title, line)
			continue
		}
		a.tray.NotifyThen(Title, line, func() { a.openTaskPage(page) })
	}
	for _, notice := range notices {
		page := notice.Page
		a.log.Info("the server has a notice", "notice", notice.Line)
		a.tray.NotifyThen(Title, notice.Line, func() { a.openTaskPage(page) })
	}
}

// rememberTold keeps the failures, warnings and notices this computer has been
// told about, those the server still lists. Saved without saveConfig's
// nudges: the server, the key and the libraries are as they were.
func (a *App) rememberTold(failures, warnings, notices []string) {
	_, err := a.saveSettings(func(c *config.Config) bool {
		if slices.Equal(c.SeenFailures, failures) && slices.Equal(c.SeenWarnings, warnings) &&
			slices.Equal(c.SeenNotices, notices) {
			return false
		}
		c.SeenFailures, c.SeenWarnings, c.SeenNotices = failures, warnings, notices
		return true
	})
	if err != nil && !errors.Is(err, errEnded) {
		a.log.Error("what was told could not be saved", "error", err)
	}
}

// openTaskPage opens a task's page on the server: a path the server sent,
// joined to the address the user typed, and nothing else
// (protocol.Client.PageURL).
func (a *App) openTaskPage(page string) {
	client := a.currentClient()
	if client == nil {
		return
	}
	address := client.PageURL(page)
	if address == "" {
		a.log.Warn("did not open a task's page: it is not a page of the server", "page", page)
		return
	}
	if err := a.desk.OpenURL(address); err != nil {
		a.log.Error("could not open a task's page", "error", err)
	}
}

func (a *App) trayState() trayState {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.state
}

// setPairingCode records the code a pairing is waiting on, so the menu
// can show it. An empty code means no pairing is in flight.
func (a *App) setPairingCode(code string) {
	a.mu.Lock()
	a.pairingCode = code
	a.mu.Unlock()
	if code != "" {
		a.setState(desktop.IconAttention, "Pairing: type "+code)
	}
}

func (a *App) currentPairing() string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.pairingCode
}

// setStopPairing keeps the way to end the wait, for the menu.
func (a *App) setStopPairing(stop context.CancelFunc) {
	a.mu.Lock()
	previous := a.stopPairing
	a.stopPairing = stop
	a.mu.Unlock()
	if previous != nil && stop != nil {
		previous()
	}
}

func (a *App) cancelPairing() {
	a.mu.Lock()
	stop := a.stopPairing
	a.stopPairing = nil
	a.pairingCode = ""
	a.mu.Unlock()
	if stop != nil {
		stop()
	}
	a.setState(desktop.IconAttention, "Not paired")
}

// Notify shows a notification: a balloon by the clock, on Windows.
func (a *App) Notify(title, text string) {
	a.tray.Notify(title, text)
}

// --- what the relay reports ----------------------------------------------

// Connected is called after every wait that answered.
func (a *App) Connected(answer protocol.WaitAnswer) {
	server := answer.ServerLibraries()
	a.mu.Lock()
	a.server = server
	a.refusalSaid = false
	if answer.TestedSlicers != nil {
		a.tested = make(map[string]bool, len(*answer.TestedSlicers))
		for _, id := range *answer.TestedSlicers {
			a.tested[id] = true
		}
	}
	stamp, changed := activity.Changed(a.running, answer)
	a.running = stamp
	if offered, said := answer.OfferedHelper(); said {
		a.offered = &offered
	}
	a.mu.Unlock()
	if changed {
		// A task started or ended: the tray asks what it is now, not at its
		// next ask.
		a.activity.Nudge()
	}
	a.heardFolders(answer.Downloads, answer.Prints)
	cfg := a.config()
	// The decision is connectedTo's, in menu.go, where it is tested.
	what := connectedTo(cfg.Account, cfg.Mapped(), server, cfg.SeenLibraries)
	if len(what.Added) > 0 {
		// Said once: the roots are seen from now on, and the next wait
		// only says which have no folder.
		var roots []string
		for _, l := range what.Added {
			roots = append(roots, l.Root)
		}
		a.saveConfig(func(c *config.Config) { c.See(roots...) })
		a.log.Warn("the server has a library this computer has no folder for", "roots", roots)
		a.Notify(Title, what.Notice)
	}
	a.setState(what.Icon, what.Line)
	a.announceUpdate()
}

// Unreachable is called when a wait did not get through.
func (a *App) Unreachable(err error, retryIn time.Duration) {
	cfg := a.config()
	a.log.Warn("the server did not answer", "error", err, "retry_in", retryIn)
	line := fmt.Sprintf("Can't reach %s, trying again", cfg.Server)
	refusal := a.platform.Refused
	if refusal.Line != "" && refusedHere(err, retryIn) {
		line = refusal.Line
		a.mu.Lock()
		said := a.refusalSaid
		a.refusalSaid = true
		a.mu.Unlock()
		if !said {
			a.log.Warn("this computer itself seems to refuse the helper the network")
			a.Notify(Title, refusal.Notice)
		}
	}
	a.setState(desktop.IconAttention, line)
}

// refusedHere is whether this computer, and not the server, is what keeps
// the helper from it: no route to a host is what a Mac answers, at once,
// for an app it keeps off the local network, while a server switched off
// never answers at all (measured: 30 s and more). Only once the tries are
// at their slowest, since a Mac waking up has no route for a moment
// either.
func refusedHere(err error, retryIn time.Duration) bool {
	return errors.Is(err, syscall.EHOSTUNREACH) && retryIn >= relay.Backoff[len(relay.Backoff)-1]
}

// KeyRejected is called when the server refused this computer's key.
func (a *App) KeyRejected() {
	// Only the server that issued the key may revoke it. rebuildClient
	// does not send it elsewhere, so this cannot normally be reached with
	// the addresses apart - and if it ever is, a 401 from a stranger must
	// not cost a pairing that is still good.
	if cfg := a.config(); cfg.KeyServer != "" && cfg.KeyServer != cfg.Server {
		a.log.Warn("a server that did not issue this key refused it; the key is kept",
			"server", cfg.Server, "key_server", cfg.KeyServer)
		return
	}
	a.log.Warn("the server no longer accepts this computer's key")
	err := a.write(a.store.ClearKey)
	if errors.Is(err, errEnded) {
		return
	}
	if err != nil {
		a.log.Error("the key could not be removed", "error", err)
	}
	a.rebuildClient()
	a.printers.Nudge()
	a.activity.Nudge()
	a.setState(desktop.IconAttention, "Not paired")
	a.Notify(Title, "This computer is no longer paired. Open the helper's menu to pair it again.")
}

// --- the menu ------------------------------------------------------------

func (a *App) menu() []desktop.MenuItem {
	// The shape is decided in menu.go, which is plain Go and tested; this
	// gathers the state and says what a click means.
	cfg := a.config()
	state := a.trayState()
	return buildMenu(
		menuState{
			Printers:      a.printers.Answer(),
			Activity:      a.activity.Current(),
			Clock:         time.Now(),
			PairingCode:   a.currentPairing(),
			Paired:        a.store.Key() != "",
			Libraries:     libraryLines(a.serverLibraries(), cfg),
			Downloads:     downloadsLine(a.serverDownloads(), cfg),
			Prints:        printsLines(a.serverPrints(), cfg),
			Headline:      a.headline(cfg),
			StateLine:     state.line,
			Version:       buildinfo.Describe(),
			Update:        a.updateAvailable(),
			RunsAtLogin:   a.runsAtLogin(),
			BringsToFront: cfg.BringsToFront(),
			Platform:      a.platform,
			Slicers:       a.slicerList(),
			Tested:        a.testedSlicers(),
		},
		menuActions{
			OpenPrinter: func(page, name string) {
				if err := a.desk.OpenURL(page); err != nil {
					a.log.Error("could not open a printer's page", "printer", name, "error", err)
				}
			},
			OpenTaskPage:  a.openTaskPage,
			OpenComputers: a.openComputers,
			StopPairing:   a.cancelPairing,
			Pair:          func() { a.dialog(a.pair) },
			ChooseLibrary: func(root string) { a.dialog(func() { a.chooseLibrary(root, true) }) },
			OpenPacks:     a.openPacks,
			OpenManual:    a.openManual,
			ToggleStartup: a.toggleStartup,
			ToggleFront:   a.toggleFront,
			ChangeServer:  func() { a.dialog(a.changeServer) },
			OpenLogFolder: a.openLogFolder,
			Remove:        a.removeFromComputer,
			UpdateItself:  func() { a.dialog(a.updateItself) },
			Quit:          a.tray.Quit,
			Slicers: slicerActions{
				Toggle: func(id string, enabled bool) {
					a.saveConfig(func(c *config.Config) { c.Slicers = c.Slicers.SetEnabled(id, enabled) })
					a.refreshList()
				},
				Choose: func(id, program string) {
					a.saveConfig(func(c *config.Config) { c.Slicers = c.Slicers.Choose(id, program) })
					a.refreshList()
				},
				Remove: func(id string) {
					a.saveConfig(func(c *config.Config) { c.Slicers = c.Slicers.RemoveCustom(id) })
					a.refreshList()
				},
				Rescan: func() { a.rescanSlicers(true) },
				Add:    func() { a.dialog(a.addCustomSlicer) },
			},
		},
	)
}

func (a *App) headline(cfg config.Config) string {
	name := cfg.ComputerName
	if name == "" {
		name, _ = os.Hostname()
	}
	if name == "" {
		return Title
	}
	return Title + " on " + name
}

// updateAvailable is the helper the server offers when it is newer than
// this one, or "". Newer by the installer's own rule (install.Newer):
// the version, then the build time; an old server sends no time, and
// then any other build is offered.
func (a *App) updateAvailable() string {
	return newerOffered(a.offeredHelper(), thisBuild())
}

// offeredHelper is the helper the server offers, as the last wait that
// said it, or whoami at the start.
func (a *App) offeredHelper() protocol.Shipped {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.offered != nil {
		return *a.offered
	}
	return a.who.ShippedHelper()
}

// thisBuild is the helper running, as the installer compares builds.
func thisBuild() install.Build {
	return install.Build{Version: buildinfo.Version, Time: buildinfo.Time()}
}

// newerOffered is the offered helper's version when it is newer than
// this one, or "".
func newerOffered(offered protocol.Shipped, this install.Build) string {
	if offered.Version == "" || offered.Version == this.Version {
		return ""
	}
	if !offered.Time().IsZero() && !install.Newer(install.Build{Version: offered.Version, Time: offered.Time()}, this) {
		return ""
	}
	return offered.Version
}

// announceUpdate tells once, in a notification, that the server offers a
// newer helper: at the start, and after a wait, which says the server's
// build every time, so a helper left running hears of a rebuild within
// one wait. Clicked, it opens the Computers page, where the update is, or, on
// a desktop that installs its own update (a Mac), does what the menu's
// line does, which asks first; the menu's "Update available" stays until
// it is installed.
func (a *App) announceUpdate() {
	update := a.updateAvailable()
	if update == "" || !a.rememberUpdateNotified(update) {
		return
	}
	a.log.Info("the server offers a newer helper", "version", update, "this", buildinfo.Version)
	if a.platform.UpdatesItself {
		a.tray.NotifyThen(Title, "An update to the helper is available ("+update+"). Click here to install it.",
			func() { a.dialog(a.updateItself) })
		return
	}
	a.Notify(Title, "An update to the helper is available ("+update+"). Click here to get it from the Computers page.")
}

// rememberUpdateNotified keeps the build this computer was told of, and
// says whether it is a new one, so that each is told once, a restart
// included. Saved without saveConfig's nudges, as rememberTold is.
func (a *App) rememberUpdateNotified(update string) bool {
	changed, err := a.saveSettings(func(c *config.Config) bool {
		if c.NotifiedUpdate == update {
			return false
		}
		c.NotifiedUpdate = update
		return true
	})
	if err != nil && !errors.Is(err, errEnded) {
		a.log.Error("the update told could not be saved", "error", err)
	}
	return changed
}

func (a *App) runsAtLogin() bool {
	return a.desk.RunsAtLogin()
}

func (a *App) toggleStartup() {
	exe, err := os.Executable()
	if err != nil {
		a.log.Error("could not find this program's own path", "error", err)
		return
	}
	on := !a.runsAtLogin()
	if err := a.desk.SetRunAtLogin(exe, on); err != nil {
		a.log.Error("could not change whether the helper starts at login", "error", err)
		a.Notify(Title, "That could not be changed: "+err.Error())
		return
	}
	a.log.Info("start at login changed", "on", on)
}

// toggleFront ticks or unticks "Bring opened windows to the front".
// Kept in config.json: unlike starting at login, nothing outside the
// helper holds this one.
func (a *App) toggleFront() {
	on := !a.config().BringsToFront()
	a.saveConfig(func(c *config.Config) { c.OpenBehind = !on })
	a.desk.SetBringToFront(on)
	a.log.Info("bring opened windows to the front changed", "on", on)
}

func (a *App) openComputers() {
	a.openPage("the Computers page", (*protocol.Client).ComputersURL)
}

// openPacks opens the front of OmniChest 3D, the pack list.
func (a *App) openPacks() {
	a.openPage("OmniChest 3D", (*protocol.Client).PacksURL)
}

// openManual opens the manual on the server. It needs no key, so a
// helper that is not paired yet opens it too.
func (a *App) openManual() {
	a.openPage("the manual", (*protocol.Client).ManualURL)
}

// openPage opens one of the server's pages in the browser, or asks for
// the server's address first if there is none.
func (a *App) openPage(name string, address func(*protocol.Client) string) {
	cfg := a.config()
	if cfg.Server == "" {
		a.dialog(func() { a.askServer() })
		return
	}
	client := a.currentClient()
	if client == nil {
		return
	}
	if err := a.desk.OpenURL(address(client)); err != nil {
		a.log.Error("could not open "+name, "error", err)
	}
}

func (a *App) openLogFolder() {
	if err := a.desk.OpenFolder(a.store.Dir()); err != nil {
		a.log.Error("could not open the log folder", "error", err)
	}
}

// removeFromComputer is "Remove from this computer…", on a desktop with
// no list of installed programs to remove the helper from
// (desktop.Platform.RemoveInMenu). It starts this program again with
// --uninstall, the same as removing it from Settings › Apps on Windows:
// that copy asks, asks this one to quit, revokes the key and removes
// what was installed.
func (a *App) removeFromComputer() {
	exe, err := os.Executable()
	if err != nil {
		a.log.Error("could not find this program's own path", "error", err)
		return
	}
	if err := a.desk.Launch(exe, []string{UninstallArg}, filepath.Dir(exe)); err != nil {
		a.log.Error("could not start the removal", "error", err)
		a.Notify(Title, "The helper could not be removed: "+err.Error())
	}
}

// --- dialogs, one at a time ----------------------------------------------

// dialog queues something that shows a window. Only one runs at a time:
// two dialogs at once would fight over the foreground, and only one
// waits, so a queue cannot build up behind a window somebody has walked
// away from.
func (a *App) dialog(do func()) bool {
	select {
	case a.ui <- do:
		return true
	default:
		a.Notify(Title, "The helper is already asking you something.")
		return false
	}
}

func (a *App) runUI(ctx context.Context) {
	for {
		select {
		case <-ctx.Done():
			return
		case do := <-a.ui:
			do()
		}
	}
}
