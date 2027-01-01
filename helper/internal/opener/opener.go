// Package opener turns one request from the server into a slicer launch,
// or into a reason why not (architecture.md, "The helper").
//
// This is where "the server can ask, never command" lives. The server
// names a slicer by id and gives path segments under a library root; the
// program to run, and the folder those segments are joined onto, come
// only from this computer. No command interpreter is ever involved: a
// slicer is started with an argument list, and a pack's folder is handed
// to Explorer as a path.
package opener

import (
	"errors"
	"fmt"
	"io/fs"
	"strings"
	"sync"
	"syscall"
	"time"

	"omnichest3d/helper/internal/cmdline"
	"omnichest3d/helper/internal/plaintext"
	"omnichest3d/helper/internal/protocol"
	"omnichest3d/helper/internal/slicers"
	"omnichest3d/helper/internal/winpath"
)

// Launcher starts things on this computer. The Windows one starts a
// program with os/exec, which quotes each argument and calls
// CreateProcessW; no command interpreter reads the command line.
type Launcher interface {
	Launch(program string, args []string, dir string) error
	// Activate starts a Microsoft Store app by its app id, with the same
	// argument list. A packaged program cannot be run from its folder:
	// Windows starts it, through IApplicationActivationManager, and the
	// arguments are quoted exactly as os/exec would quote them.
	Activate(appID string, args []string) error
	// OpenFolder shows a folder in Explorer. It asks Windows to EXPLORE
	// the path - a verb only a folder has - so a file that took the
	// folder's place after the checks is neither opened nor run.
	OpenFolder(path string) error
	// ShowFile shows a file's folder in Explorer with the file selected.
	// Selecting is all it asks of the shell, so the file is never opened
	// or run, whatever it turns out to be.
	ShowFile(path string) error
	// OpenDocument opens a file in the computer's default program for its
	// kind, as a double-click does. That could run a program, so the opener
	// hands over only files with one of documentEndings.
	OpenDocument(path string) error
	// StartSandboxed starts a slicer that runs in a sandbox, which is
	// started its own way (slicers.Slicer.Sandbox): on Linux a Flatpak by
	// its id, each file handed in through the document portal, and a
	// Snap once it is clear it can read every file - or the reason it
	// cannot, in the words the person sees. `args` go before the files.
	// Windows has none.
	StartSandboxed(slicer slicers.Slicer, args, files []string) error
}

// Files answers questions about this computer's filesystem.
type Files interface {
	// FullPath resolves a path the way Windows would, so a name the
	// checks missed cannot still point somewhere else.
	FullPath(path string) (string, error)
	// IsRegularFile reports whether the path is a file that can be opened.
	IsRegularFile(path string) (bool, error)
	// IsDirectory reports whether the path is a folder.
	IsDirectory(path string) (bool, error)
	// ANSISafe reports whether this path survives Windows' best-fit
	// conversion to the active code page with its quoting intact - what a
	// program that reads GetCommandLineA would be handed.
	ANSISafe(path string) bool
	// IsProgram reports whether a slicer's program is one this platform
	// starts as itself: on Windows an .exe (slicers.Runnable), on Linux a
	// file allowed to run.
	IsProgram(path string) bool
}

// Notifier shows a message next to the clock. Paths are a platform's
// rules for the paths a request names: whether a segment the server
// sent may be a name at all, how segments join under a library's
// folder, whether the result stays under it, and a program's folder.
// Windows' are winpath.Rules; a Linux desktop's are its own.
type Paths interface {
	CheckSegment(segment string) *winpath.Problem
	Join(root string, segments ...string) string
	Under(path, root string) bool
	Dir(path string) string
}

type Notifier interface {
	Notify(title, text string)
}

// Library is the folder this computer sees one of the server's libraries
// at.
type Library struct {
	ServerRoot string
	Local      string
	// Share is the share Local is on, smb://server/share, when the
	// desktop opened it and can open it again - a folder of GNOME's gvfs
	// or Plasma's kio-fuse - or "" (desktop.Desktop.ShareOf).
	Share string
	// Called is what a failure calls Local: "the library's folder" when it
	// is empty, or "the print folder".
	Called string
}

// Opener answers one request at a time.
type Opener struct {
	Slicers func() []slicers.Slicer
	// Libraries is a folder for each server library this computer has one
	// for.
	Libraries func() []Library
	// Downloads is this computer's folder for the server's download
	// folder, if it has one. Only an open_downloads request reaches it: a
	// path in it is never resolved, and no file in it is ever opened.
	Downloads func() (Library, bool)
	// Prints is a folder for each of the server's print folders this
	// computer has one for. A show_print request and an open_sliced request
	// reach them: a file in one is shown in its folder, or opened in a
	// program that reads its format.
	Prints   func() []Library
	Files    Files
	Launcher Launcher
	Notifier Notifier
	// Paths are the platform's path rules; nil is Windows'
	// (winpath.Rules), in which this package's tests are written.
	Paths Paths
	// FileManager names what shows a folder, in the notifications:
	// "Explorer" when it is empty.
	FileManager string
	// NotAProgram ends "<slicer> is set to <file>, which ...":
	// "is not a program (.exe)" when it is empty (desktop.Platform).
	NotAProgram string
	Now         func() time.Time

	// MaxPerMinute caps how many programs may be started in a minute,
	// so a stuck page cannot open a hundred CHITUBOX windows.
	MaxPerMinute int

	mu     sync.Mutex
	starts []time.Time
}

// DefaultMaxPerMinute is the cap when none is set.
const DefaultMaxPerMinute = 10

// MaxFilesPerOpen is the most models one open_models request may hand a
// slicer: the server's own limit, held here as well, because the server
// can only ask.
const MaxFilesPerOpen = 10

// maxCommandLine is Windows' limit on a command line, in UTF-16 units
// with the terminating NUL (CreateProcessW). Ten long share paths come
// nowhere near it, but a launch over it fails with a reason nobody could
// read, so it is refused here with one.
const maxCommandLine = 32767

// Kinds are the requests this helper handles - what it declares to the
// server with every wait, and so all the server will ever hand it.
var Kinds = []string{protocol.KindOpen, protocol.KindIdentify, protocol.KindOpenFolder, protocol.KindOpenModels, protocol.KindShowFile, protocol.KindOpenDownloads, protocol.KindShowPrint, protocol.KindOpenSliced, protocol.KindOpenDocument}

func (o *Opener) paths() Paths {
	if o.Paths != nil {
		return o.Paths
	}
	return winpath.Rules{}
}

func (o *Opener) fileManager() string {
	if o.FileManager != "" {
		return o.FileManager
	}
	return "Explorer"
}

func (o *Opener) notAProgram() string {
	if o.NotAProgram != "" {
		return o.NotAProgram
	}
	return "is not a program (.exe)"
}

func (o *Opener) now() time.Time {
	if o.Now != nil {
		return o.Now()
	}
	return time.Now()
}

// Handle carries out one request and returns what to report.
func (o *Opener) Handle(req protocol.Request) protocol.Result {
	switch req.Kind {
	case protocol.KindIdentify:
		return o.identify(req)
	case protocol.KindOpen:
		return o.open(req)
	case protocol.KindOpenFolder:
		return o.openFolder(req)
	case protocol.KindOpenModels:
		return o.openModels(req)
	case protocol.KindShowFile:
		return o.showFile(req)
	case protocol.KindOpenDownloads:
		return o.openDownloads(req)
	case protocol.KindShowPrint:
		return o.showPrint(req)
	case protocol.KindOpenSliced:
		return o.openSliced(req)
	case protocol.KindOpenDocument:
		return o.openDocument(req)
	default:
		return protocol.Failed(protocol.ErrUnsupported, "this helper does not know how to "+clip(req.Kind, 40))
	}
}

func (o *Opener) identify(req protocol.Request) protocol.Result {
	// Both come straight from the server's JSON, so a NUL or a line break
	// in either would reach the balloon - and a NUL used to crash the
	// helper there. Clipped like every other string this file shows.
	who := clip(plaintext.Line(req.RequestedBy), 64)
	if who == "" {
		who = "Someone"
	}
	text := who + " checked this computer from OmniChest 3D"
	if address := clip(plaintext.Line(req.BrowserAddress), 64); address != "" {
		text += " (" + address + ")"
	}
	o.notify("OmniChest 3D", text+".")
	return protocol.Result{OK: true}
}

func (o *Opener) open(req protocol.Request) protocol.Result {
	if req.Model == nil {
		return protocol.Failed(protocol.ErrOther, "the request named no model")
	}
	slicer, failure, ok := o.runnableSlicer(req.Slicer)
	if !ok {
		return failure
	}
	full, failure, ok := o.checkFile(slicer, req.Model.Format, req.LibraryRoot, req.Path)
	if !ok {
		return failure
	}
	if !o.allowStart() {
		return protocol.Failed(protocol.ErrOther, "too many were opened in the last minute")
	}
	if err := o.launch(slicer, []string{full}); err != nil {
		return protocol.Failed(protocol.ErrLaunchFailed, clip(err.Error(), 300))
	}
	o.notify("OmniChest 3D", "Opening "+winpath.Base(full)+" in "+slicer.Name+".")
	return protocol.Result{OK: true}
}

// openSliced opens a file that is already sliced for a printer in one
// program: the G-code viewer, or a slicer that shows the format. Every
// check is a model's (checkFile). The file is in a library, or in a print
// folder, as a shown print's is (showPrint).
func (o *Opener) openSliced(req protocol.Request) protocol.Result {
	if req.File == nil {
		return protocol.Failed(protocol.ErrOther, "the request named no file")
	}
	slicer, failure, ok := o.runnableSlicer(req.Slicer)
	if !ok {
		return failure
	}
	root := req.LibraryRoot
	library, ok := o.fileFolder(root)
	if !ok {
		return protocol.Failed(protocol.ErrNotMapped,
			"no folder is set for the server's "+clip(plaintext.Line(root), 200))
	}
	full, failure, ok := o.checkFileIn(library, slicer, req.File.Format, req.Path)
	if !ok {
		return failure
	}
	if !o.allowStart() {
		return protocol.Failed(protocol.ErrOther, "too many were opened in the last minute")
	}
	if err := o.launch(slicer, []string{full}); err != nil {
		return protocol.Failed(protocol.ErrLaunchFailed, clip(err.Error(), 300))
	}
	o.notify("OmniChest 3D", "Opening "+winpath.Base(full)+" in "+slicer.Name+".")
	return protocol.Result{OK: true}
}

// documentEndings are the only files that are opened in the computer's
// default program, whatever the server asks. The default program of an .exe
// or a .bat is the file itself, and this list is what keeps such a file from
// being run.
var documentEndings = []string{"pdf", "txt", "md"}

// openDocument opens a document in the default program of this computer:
// Open on the Documents tab. The file is in a library, and it is found as a
// model is. Its name must end as a document's does, and so must the path
// that is handed over.
func (o *Opener) openDocument(req protocol.Request) protocol.Result {
	if req.File == nil {
		return protocol.Failed(protocol.ErrOther, "the request named no file")
	}
	library, ok := o.library(req.LibraryRoot)
	if !ok {
		return noLibrary(req.LibraryRoot)
	}
	full, failure, ok := o.fileIn(library, req.Path)
	if !ok {
		return failure
	}
	for _, name := range []string{req.Path[len(req.Path)-1], full} {
		if ext := winpath.Ext(name); !contains(documentEndings, ext) {
			return protocol.Failed(protocol.ErrUnsupportedFormat,
				"this helper opens ."+strings.Join(documentEndings, ", .")+" files in their default program, and no ."+clip(ext, 16)+" file")
		}
	}
	if !o.allowStart() {
		return protocol.Failed(protocol.ErrOther, "too many were opened in the last minute")
	}
	if err := o.Launcher.OpenDocument(full); err != nil {
		return protocol.Failed(protocol.ErrLaunchFailed, clip(err.Error(), 300))
	}
	o.notify("OmniChest 3D", "Opening "+winpath.Base(full)+".")
	return protocol.Result{OK: true}
}

// openModels opens the models ticked on a pack page in one slicer, with
// ONE launch carrying every path. One launch per model would not do: a
// Cura reached with --single-instance clears its plate for each launch
// (the fourth round).
//
// All or nothing: every file goes through every check a single model
// does, and one that fails any of them stops the lot before anything is
// started. The detail names that file.
func (o *Opener) openModels(req protocol.Request) protocol.Result {
	if len(req.Models) == 0 {
		return protocol.Failed(protocol.ErrOther, "the request named no model")
	}
	if len(req.Models) > MaxFilesPerOpen {
		return protocol.Failed(protocol.ErrOther,
			fmt.Sprintf("%d models were sent; this helper opens up to %d at once", len(req.Models), MaxFilesPerOpen))
	}
	slicer, failure, ok := o.runnableSlicer(req.Slicer)
	if !ok {
		return failure
	}
	var fulls []string
	seen := map[string]bool{}
	for _, model := range req.Models {
		full, failure, ok := o.checkFile(slicer, model.Format, req.LibraryRoot, model.Path)
		if !ok {
			return protocol.Failed(failure.Error, fileLabel(model.Path)+": "+failure.Detail)
		}
		// The same path twice is passed once. Not compared without case: on
		// the server's share R10.stl and r10.stl are two files, each opened
		// by its own name - 130 such in 16 packs of one library, of which
		// this passed the first alone.
		if !seen[full] {
			seen[full] = true
			fulls = append(fulls, full)
		}
	}
	args := append(append([]string{}, slicer.Args...), fulls...)
	if length := cmdline.Length(append([]string{slicer.Program}, args...)); length >= maxCommandLine {
		return protocol.Failed(protocol.ErrOther,
			fmt.Sprintf("the command line would be %d characters long, and Windows takes %d", length, maxCommandLine-1))
	}
	// One start of the minute's ten, however many files it carries: it is
	// programs started that the cap is about.
	if !o.allowStart() {
		return protocol.Failed(protocol.ErrOther, "too many were opened in the last minute")
	}
	if err := o.launch(slicer, fulls); err != nil {
		return protocol.Failed(protocol.ErrLaunchFailed, clip(err.Error(), 300))
	}
	o.notify("OmniChest 3D", "Opening "+severalName(req.Pack, fulls)+" in "+slicer.Name+".")
	return protocol.Result{OK: true}
}

// severalName is what a balloon calls the files one open_models request
// started: the file's own name for one, "3 models from <pack>" for more.
// The pack's name is the server's, so it is made plain first.
func severalName(pack *protocol.Pack, fulls []string) string {
	if len(fulls) == 1 {
		return winpath.Base(fulls[0])
	}
	name := ""
	if pack != nil {
		name = strings.TrimSpace(clip(plaintext.Line(pack.Name), 64))
	}
	if name == "" {
		return fmt.Sprintf("%d models", len(fulls))
	}
	return fmt.Sprintf("%d models from %s", len(fulls), name)
}

// fileLabel names a file in a failure's detail: its name as the server
// sent it, clipped.
func fileLabel(path []string) string {
	if len(path) == 0 {
		return "a model"
	}
	return clip(plaintext.Line(path[len(path)-1]), 64)
}

// runnableSlicer is the slicer the server named, if this computer has it,
// uses it, and it is a program.
func (o *Opener) runnableSlicer(id string) (slicers.Slicer, protocol.Result, bool) {
	slicer, ok := o.slicer(id)
	if !ok {
		return slicers.Slicer{}, protocol.Failed(protocol.ErrUnknownSlicer,
			"this computer has no slicer called "+clip(id, 64)), false
	}
	// The last stop for a batch file: a slicer whose program is a .cmd or
	// a .bat is started by the command interpreter, which re-parses the
	// command line - and the model's name is on it. Refused here as well
	// as where it is added, because the settings file is a file somebody
	// can edit.
	if !o.Files.IsProgram(slicer.Program) {
		return slicers.Slicer{}, protocol.Failed(protocol.ErrLaunchFailed,
			slicer.Name+" is set to "+clip(winpath.Base(slicer.Program), 64)+", which "+o.notAProgram()), false
	}
	return slicer, protocol.Result{}, true
}

// checkFile is every check one model's file goes through before a slicer
// may be handed it (architecture.md, "Before anything is opened"): the
// format, the file's own name, the path under this computer's folder for
// the library, that it is a file, and that its name survives the trip.
// It returns the path as the slicer will be given it.
func (o *Opener) checkFile(slicer slicers.Slicer, format, libraryRoot string, path []string) (string, protocol.Result, bool) {
	if failure, ok := checkFormat(slicer, format, path); !ok {
		return "", failure, false
	}
	library, ok := o.library(libraryRoot)
	if !ok {
		return "", noLibrary(libraryRoot), false
	}
	return o.checkFileIn(library, slicer, format, path)
}

// checkFormat is whether the slicer opens `format`, and the file's own name
// is of it.
func checkFormat(slicer slicers.Slicer, format string, path []string) (protocol.Result, bool) {
	name := ""
	if len(path) > 0 {
		name = path[len(path)-1]
	}
	format = strings.ToLower(strings.TrimPrefix(format, "."))
	if !contains(slicer.Formats, format) {
		return protocol.Failed(protocol.ErrUnsupportedFormat, slicer.Name+" does not open ."+clip(format, 16)+" files"), false
	}
	// The name has the last word: a slicer that opens .stl must not be
	// handed a .ini because the server called it one.
	if ext := formatOf(name); ext != format {
		return protocol.Failed(protocol.ErrUnsupportedFormat,
			fmt.Sprintf("the file is a .%s, not a .%s", clip(ext, 16), clip(format, 16))), false
	}
	return protocol.Result{}, true
}

// formatOf is the format a file's name says it has: its extension, and
// slicers.Sliced3MF for a sliced plate in the container of a 3MF, which a
// program that opens a .3mf need not open.
func formatOf(name string) string {
	if strings.HasSuffix(strings.ToLower(winpath.Base(name)), "."+slicers.Sliced3MF) {
		return slicers.Sliced3MF
	}
	return winpath.Ext(name)
}

// checkFileIn is checkFile for a folder of this computer's already found.
func (o *Opener) checkFileIn(library Library, slicer slicers.Slicer, format string, path []string) (string, protocol.Result, bool) {
	if failure, ok := checkFormat(slicer, format, path); !ok {
		return "", failure, false
	}
	return o.fileIn(library, path)
}

// fileIn is the file that `path` names in a folder of this computer's: that
// it is a file, and that its name survives the trip to a program.
func (o *Opener) fileIn(library Library, path []string) (string, protocol.Result, bool) {
	full, failure, ok := o.resolveIn(library, path, "file")
	if !ok {
		return "", failure, false
	}
	regular, err := o.Files.IsRegularFile(full)
	if err != nil {
		return "", o.notThere(library, full, err), false
	}
	if !regular {
		return "", protocol.Failed(protocol.ErrNotFound, full), false
	}

	// Step 5b: the name, as the program will really receive it, a
	// document's default program among them. os/exec and cmdline.Join quote correctly for anything reading
	// GetCommandLineW, which every slicer tested here does - but "Add a
	// slicer…" takes whatever the user points at, and a C runtime that
	// builds argv from GetCommandLineA sees Windows' best-fit conversion
	// instead, in which a fullwidth quote becomes a real one. Asked of the
	// FINAL path, after FullPath and the containment check, because that
	// is the string that will be on the command line.
	if !o.Files.ANSISafe(full) {
		return "", protocol.Failed(protocol.ErrOther, "this file's name cannot be passed safely to a program"), false
	}
	return full, protocol.Result{}, true
}

// launch starts the slicer with these files, after its own arguments.
// Everything before it is the same for a Store install and a sandboxed
// one; only this differs: Windows starts a packaged program, which
// cannot be run from its folder, and a Linux desktop a Flatpak or a Snap
// its own way.
func (o *Opener) launch(slicer slicers.Slicer, files []string) error {
	args := append([]string{}, slicer.Args...)
	switch {
	case slicer.Sandbox != "":
		return o.Launcher.StartSandboxed(slicer, args, files)
	case slicer.AppID != "":
		return o.Launcher.Activate(slicer.AppID, append(args, files...))
	}
	return o.Launcher.Launch(slicer.Program, append(args, files...), o.paths().Dir(slicer.Program))
}

// openFolder shows a pack's folder in Explorer: the pack page's Open
// folder button, which replaced copying one path the server had been
// told for every computer at once. The folder is found exactly as a
// model's file is (resolve), on this computer's own folder for the
// library, and it has to BE a folder.
func (o *Opener) openFolder(req protocol.Request) protocol.Result {
	if req.Pack == nil {
		return protocol.Failed(protocol.ErrOther, "the request named no pack")
	}
	library, full, failure, ok := o.resolve(req.LibraryRoot, req.Path, "folder")
	if !ok {
		return failure
	}
	folder, err := o.Files.IsDirectory(full)
	if err != nil {
		return o.notThere(library, full, err)
	}
	if !folder {
		return protocol.Failed(protocol.ErrNotFound, full)
	}
	// No step 5b here: the path goes to Windows' shell as a wide string,
	// and no program is handed it through GetCommandLineA, which is the
	// only place best-fit conversion could change its meaning.
	if !o.allowStart() {
		return protocol.Failed(protocol.ErrOther, "too many were opened in the last minute")
	}
	if err := o.Launcher.OpenFolder(full); err != nil {
		return protocol.Failed(protocol.ErrLaunchFailed, clip(err.Error(), 300))
	}
	// The name is the server's, so it is made plain before it is shown;
	// the folder's own name if nothing is left.
	name := clip(plaintext.Line(req.Pack.Name), 64)
	if strings.TrimSpace(name) == "" {
		name = winpath.Base(full)
	}
	o.notify("OmniChest 3D", "Opening "+name+" in "+o.fileManager()+".")
	return protocol.Result{OK: true}
}

// showFile shows a model's file in Explorer, selected in its folder: the
// Its folder entry of a model's Open… menu. It reaches a file deep
// inside a pack, and a corrupted one, for which the menu offers no
// slicer. The file is found exactly as one to open is (resolve), on this
// computer's own folder for the library, and it has to BE a file.
// Nothing is checked about its format: no program is handed it.
func (o *Opener) showFile(req protocol.Request) protocol.Result {
	if req.Model == nil {
		return protocol.Failed(protocol.ErrOther, "the request named no model")
	}
	library, full, failure, ok := o.resolve(req.LibraryRoot, req.Path, "file")
	if !ok {
		return failure
	}
	return o.show(library, full)
}

// showPrint shows a print's file in Explorer, selected in its folder: a
// print's Open folder. The file is in a library, or in a print folder,
// which this computer keeps a folder for apart from its libraries; it
// is found under either by the same checks as a model's.
func (o *Opener) showPrint(req protocol.Request) protocol.Result {
	if req.Print == nil {
		return protocol.Failed(protocol.ErrOther, "the request named no print")
	}
	library, ok := o.fileFolder(req.LibraryRoot)
	if !ok {
		return protocol.Failed(protocol.ErrNotMapped,
			"no folder is set for the server's "+clip(plaintext.Line(req.LibraryRoot), 200))
	}
	full, failure, ok := o.resolveIn(library, req.Path, "file")
	if !ok {
		return failure
	}
	return o.show(library, full)
}

// show has the file manager show the file at `full`, under `library`,
// selected in its folder.
func (o *Opener) show(library Library, full string) protocol.Result {
	regular, err := o.Files.IsRegularFile(full)
	if err != nil {
		return o.notThere(library, full, err)
	}
	if !regular {
		return protocol.Failed(protocol.ErrNotFound, full)
	}
	// No step 5b, as for a folder: the path goes to Windows' shell as a
	// wide string, on no program's command line.
	if !o.allowStart() {
		return protocol.Failed(protocol.ErrOther, "too many were opened in the last minute")
	}
	if err := o.Launcher.ShowFile(full); err != nil {
		return protocol.Failed(protocol.ErrLaunchFailed, clip(err.Error(), 300))
	}
	o.notify("OmniChest 3D", "Showing "+winpath.Base(full)+" in "+o.fileManager()+".")
	return protocol.Result{OK: true}
}

// openDownloads shows the server's download folder in Explorer: the
// Import page's Open download folder. The request names the folder by the
// server's root for it and nothing more, and the folder shown is the one
// this computer keeps for that root, so there is no path of the server's
// to check.
func (o *Opener) openDownloads(req protocol.Request) protocol.Result {
	var downloads Library
	ok := false
	if o.Downloads != nil {
		downloads, ok = o.Downloads()
	}
	if !ok || downloads.Local == "" || downloads.ServerRoot != req.LibraryRoot {
		return protocol.Failed(protocol.ErrNotMapped, "no folder is set for the server's download folder")
	}
	folder, err := o.Files.IsDirectory(downloads.Local)
	if err != nil {
		return o.notThere(downloads, downloads.Local, err)
	}
	if !folder {
		return protocol.Failed(protocol.ErrNotFound, clip(downloads.Local, 200))
	}
	if !o.allowStart() {
		return protocol.Failed(protocol.ErrOther, "too many were opened in the last minute")
	}
	if err := o.Launcher.OpenFolder(downloads.Local); err != nil {
		return protocol.Failed(protocol.ErrLaunchFailed, clip(err.Error(), 300))
	}
	o.notify("OmniChest 3D", "Opening the download folder in "+o.fileManager()+".")
	return protocol.Result{OK: true}
}

// library is this computer's folder for the server library at `root`.
func (o *Opener) library(root string) (Library, bool) {
	if o.Libraries == nil || root == "" {
		return Library{}, false
	}
	for _, l := range o.Libraries() {
		if l.ServerRoot == root && l.Local != "" {
			return l, true
		}
	}
	return Library{}, false
}

// printFolder is this computer's folder for the server's print folder at
// `root`.
func (o *Opener) printFolder(root string) (Library, bool) {
	if o.Prints == nil || root == "" {
		return Library{}, false
	}
	for _, l := range o.Prints() {
		if l.ServerRoot == root && l.Local != "" {
			return l, true
		}
	}
	return Library{}, false
}

// fileFolder is this computer's folder for a print folder of the server's
// or a library at `root`.
func (o *Opener) fileFolder(root string) (Library, bool) {
	if folder, ok := o.printFolder(root); ok {
		return folder, true
	}
	return o.library(root)
}

// notThere is the answer for a file or folder under `library` that could
// not be found, the download folder's own among them. When it is plainly
// missing and the library's own folder is missing too, that is the
// reason, and it is what is said: the share is not open on this computer
// - a share not mounted, or closed in Files, on Linux, a mapped drive
// not connected on Windows. The library's folder is asked about only for
// a plain "not there", so a share that is slow to answer is not asked
// twice. A share the desktop opened before, and can open again, is
// `share_closed`: the helper offers to open it. So is one this account
// may not look into, the library's folder with it: on a Mac, another
// account's share open at the folder this account's was at. A file it
// may not read in a library it can read is only that.
func (o *Opener) notThere(library Library, full string, err error) protocol.Result {
	refused := errors.Is(err, fs.ErrPermission)
	if gone(err) || refused {
		if there, _ := o.Files.IsDirectory(library.Local); !there {
			if library.Share != "" {
				return protocol.Failed(protocol.ErrShareClosed,
					clip(library.Local, 200)+" - its share, "+clip(library.Share, 120)+", is not open on this computer")
			}
			if !refused {
				what := "the library's folder"
				if library.Called != "" {
					what = library.Called
				} else if full == library.Local {
					what = "the folder"
				}
				return protocol.Failed(protocol.ErrNotFound,
					clip(library.Local, 200)+" - "+what+" is not there: is its share open on this computer?")
			}
		}
	}
	return protocol.Failed(protocol.ErrNotFound, full+" - "+clip(err.Error(), 200))
}

// gone is whether `err` says a path is not there: missing, or under a
// share whose FUSE folder outlived its program - kio-fuse's or gvfs's
// at a logout - which answers "transport endpoint is not connected"
// (measured on the test desktop).
func gone(err error) bool {
	return errors.Is(err, fs.ErrNotExist) || errors.Is(err, syscall.ENOTCONN)
}

// resolve turns path segments under one of the server's library roots
// into that library and the path they name under this computer's own
// folder for it - or into the failure to report. A model and a folder go
// through the same checks, in the same order (architecture.md, "Before
// anything is opened"); `what` only words the one about an empty path.
func (o *Opener) resolve(libraryRoot string, segments []string, what string) (Library, string, protocol.Result, bool) {
	library, ok := o.library(libraryRoot)
	if !ok {
		return library, "", noLibrary(libraryRoot), false
	}
	full, failure, ok := o.resolveIn(library, segments, what)
	return library, full, failure, ok
}

// noLibrary is the failure for a library this computer has no folder for.
func noLibrary(root string) protocol.Result {
	return protocol.Failed(protocol.ErrNotMapped,
		"no folder is set for the server's library "+clip(plaintext.Line(root), 200))
}

// resolveIn is resolve for a folder of this computer's already found.
func (o *Opener) resolveIn(library Library, segments []string, what string) (string, protocol.Result, bool) {
	if len(segments) == 0 {
		return "", protocol.Failed(protocol.ErrOther, "the request named no "+what), false
	}
	for _, segment := range segments {
		if problem := o.paths().CheckSegment(segment); problem != nil {
			code := protocol.ErrOther
			if problem.NotFound {
				code = protocol.ErrNotFound
			}
			return "", protocol.Failed(code, problem.Reason), false
		}
	}

	path := o.paths().Join(library.Local, segments...)
	full, err := o.Files.FullPath(path)
	if err != nil {
		return "", protocol.Failed(protocol.ErrNotFound, path), false
	}
	if !o.paths().Under(full, library.Local) {
		return "", protocol.Failed(protocol.ErrOther, "that path leads out of the library folder"), false
	}
	return full, protocol.Result{}, true
}

func (o *Opener) slicer(id string) (slicers.Slicer, bool) {
	for _, s := range o.Slicers() {
		if s.ID == id && s.Enabled && s.Program != "" {
			return s, true
		}
	}
	return slicers.Slicer{}, false
}

func (o *Opener) allowStart() bool {
	cap := o.MaxPerMinute
	if cap <= 0 {
		cap = DefaultMaxPerMinute
	}
	now := o.now()
	o.mu.Lock()
	defer o.mu.Unlock()
	kept := o.starts[:0]
	for _, t := range o.starts {
		if now.Sub(t) < time.Minute {
			kept = append(kept, t)
		}
	}
	o.starts = kept
	if len(o.starts) >= cap {
		return false
	}
	o.starts = append(o.starts, now)
	return true
}

func (o *Opener) notify(title, text string) {
	if o.Notifier != nil {
		o.Notifier.Notify(title, text)
	}
}

func contains(list []string, want string) bool {
	for _, item := range list {
		if item == want {
			return true
		}
	}
	return false
}

// clip keeps a message short, and keeps whole characters.
func clip(s string, max int) string {
	runes := []rune(s)
	if len(runes) <= max {
		return s
	}
	return string(runes[:max]) + "…"
}
