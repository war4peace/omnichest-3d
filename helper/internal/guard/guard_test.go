// Package guard has no code: it holds the rules about this program that
// are easier to check than to remember (architecture.md, "The helper").
package guard

import (
	"encoding/json"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
)

func helperRoot(t *testing.T) string {
	t.Helper()
	root, err := filepath.Abs(filepath.Join("..", ".."))
	if err != nil {
		t.Fatal(err)
	}
	return root
}

func goFiles(t *testing.T, root string) map[string]string {
	t.Helper()
	files := map[string]string{}
	err := filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if entry.IsDir() && entry.Name() == "winres" {
			return fs.SkipDir
		}
		if entry.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
			return nil
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		rel, _ := filepath.Rel(root, path)
		files[rel] = string(data)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(files) < 10 {
		t.Fatalf("only %d source files were found - is this the right folder?", len(files))
	}
	return files
}

// TestNothingRunsThroughAShell is the rule the whole design rests on: a
// model's name comes from a vendor's archive, and the helper is handed
// it by a server. Nothing it touches may ever be read as a command.
//
// zenity.Notify is in the list for the same reason. On Windows it writes
// the text into a PowerShell here-string, so a file called $(…) would
// run as code. The helper draws its own balloons instead
// (winapi.Tray.Notify).
func TestNothingRunsThroughAShell(t *testing.T) {
	banned := []string{"zenity.Notify", "powershell", "cmd.exe", "cmd /c", "/bin/sh", "syscall.Exec"}
	for name, source := range goFiles(t, helperRoot(t)) {
		lower := strings.ToLower(source)
		for _, phrase := range banned {
			if strings.Contains(lower, strings.ToLower(phrase)) {
				t.Errorf("%s mentions %q", name, phrase)
			}
		}
	}
}

// TestNoStringReachesWindowsThroughStringToUTF16: x/sys's StringToUTF16
// panics on a NUL, and a server string with one in it crashed the
// helper from inside the tray's window procedure. winapi's encodeUTF16
// and utf16 take a NUL without panicking.
func TestNoStringReachesWindowsThroughStringToUTF16(t *testing.T) {
	for name, source := range goFiles(t, helperRoot(t)) {
		if strings.Contains(source, "windows.StringToUTF16(") {
			t.Errorf("%s calls windows.StringToUTF16, which panics on a NUL", name)
		}
	}
}

// TestOnlyOnePackageTalksToWindows keeps the split that lets everything
// else be tested on the Linux server this is built on: Windows' own calls
// only in internal/winapi and main, the dialogs library only in
// internal/dialogs, which every platform's desktop uses, and main, and
// the Linux desktop's session bus and tray only in internal/linuxdesk.
func TestOnlyOnePackageTalksToWindows(t *testing.T) {
	root := helperRoot(t)
	allowed := map[string][]string{
		`"golang.org/x/sys/windows"`:  {"internal/winapi", "."},
		`"github.com/ncruces/zenity"`: {"internal/dialogs", "."},
		`"github.com/godbus/dbus/v5"`: {"internal/linuxdesk"},
		`"fyne.io/systray"`:           {"internal/linuxdesk", "internal/macdesk"},
	}
	for name, source := range goFiles(t, root) {
		for imported, dirs := range allowed {
			if strings.Contains(source, imported) && !slices.Contains(dirs, filepath.Dir(name)) {
				t.Errorf("%s imports %s; only %v may", name, imported, dirs)
			}
		}
	}
}

// TestTheProgramLogicTalksToNoPlatform keeps internal/app, and the interface
// it is written against, free of every platform: what the helper does is
// decided once, and each platform only carries it out. A file of
// internal/app that called Windows, or the dialogs library, directly would
// build on Windows alone and be out of reach of the tests that drive the app
// against a fake desktop.
func TestTheProgramLogicTalksToNoPlatform(t *testing.T) {
	root := helperRoot(t)
	fileSet := token.NewFileSet()
	banned := []string{
		"golang.org/x/sys/windows", "golang.org/x/sys/windows/registry", "github.com/ncruces/zenity",
		"github.com/godbus/dbus/v5", "fyne.io/systray",
		"omnichest3d/helper/internal/winapi", "omnichest3d/helper/internal/dialogs",
		"omnichest3d/helper/internal/linuxdesk", "omnichest3d/helper/internal/macdesk",
	}
	checked := 0
	for name, source := range goFiles(t, root) {
		dir := filepath.Dir(name)
		if dir != "internal/app" && dir != "internal/desktop" {
			continue
		}
		checked++
		parsed, err := parser.ParseFile(fileSet, filepath.Join(root, name), nil, parser.ImportsOnly)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if strings.Contains(source, "//go:build") {
			t.Errorf("%s has a build line; the program logic builds everywhere", name)
		}
		for _, spec := range parsed.Imports {
			path, _ := strconv.Unquote(spec.Path.Value)
			if slices.Contains(banned, path) {
				t.Errorf("%s imports %s", name, path)
			}
		}
		if strings.HasSuffix(name, "_windows.go") || strings.HasSuffix(name, "_linux.go") ||
			strings.HasSuffix(name, "_darwin.go") {
			t.Errorf("%s is one platform's; the program logic builds everywhere", name)
		}
	}
	if checked < 5 {
		t.Fatalf("only %d files of internal/app and internal/desktop were checked", checked)
	}
}

// TestEveryWindowsOnlyFileSaysSo catches a file that would break the
// Linux build by being compiled where it cannot work.
func TestEveryWindowsOnlyFileSaysSo(t *testing.T) {
	for name, source := range goFiles(t, helperRoot(t)) {
		windowsOnly := strings.Contains(source, `"golang.org/x/sys/windows"`)
		tagged := strings.Contains(source, "//go:build windows")
		if windowsOnly && !tagged {
			t.Errorf("%s uses Windows calls without a //go:build windows line", name)
		}
		if strings.HasSuffix(name, "_windows.go") && !tagged {
			t.Errorf("%s is named for Windows but carries no build line", name)
		}
	}
}

// TestTheIconsAreThere checks the resource file against the folder, so a
// renamed icon fails here rather than in a build on the day of a release.
func TestTheIconsAreThere(t *testing.T) {
	root := helperRoot(t)
	data, err := os.ReadFile(filepath.Join(root, "winres", "winres.json"))
	if err != nil {
		t.Fatal(err)
	}
	var resources struct {
		Icons map[string]map[string][]string `json:"RT_GROUP_ICON"`
	}
	if err := json.Unmarshal(data, &resources); err != nil {
		t.Fatal(err)
	}
	// winapi/tray_windows.go loads these by name.
	for _, wanted := range []string{
		"APP", "ATTENTION", "BUSY", "PRINTING", "BUSY_PRINTING",
		"WARNING", "BUSY_WARNING", "PRINTING_WARNING", "BUSY_PRINTING_WARNING",
	} {
		group, ok := resources.Icons[wanted]
		if !ok {
			t.Fatalf("winres.json has no %s icon", wanted)
		}
		for _, files := range group {
			if len(files) == 0 {
				t.Errorf("%s has no images", wanted)
			}
			for _, file := range files {
				if _, err := os.Stat(filepath.Join(root, "winres", file)); err != nil {
					t.Errorf("%s: %v - run tools/helper_icons.py", wanted, err)
				}
			}
		}
	}
}

// TestFixedSizeDialogsGetOneShortLine holds this rule: on Windows,
// zenity's own dialogs (entry, list, progress) are a fixed-width window
// with a single-line label, so a long or multi-line prompt is silently
// cut off. A pairing dialog could show "On
// http://192.0.2.212:9791/computers, op..." and no code at all.
//
// Only the message boxes (Info, Warning, Error, Question) are real
// MessageBoxes, which size themselves around the text and keep its line
// breaks, so anything that has to be read in full belongs in one.
func TestFixedSizeDialogsGetOneShortLine(t *testing.T) {
	// What fits the 241-unit label at the default font, with room to
	// spare for a wider one.
	const widest = 48
	fixed := map[string]bool{"Entry": true, "List": true, "ListMultiple": true, "ListItems": true, "ListMultipleItems": true}

	root := helperRoot(t)
	fileSet := token.NewFileSet()
	checked := 0
	for name := range goFiles(t, root) {
		parsed, err := parser.ParseFile(fileSet, filepath.Join(root, name), nil, parser.SkipObjectResolution)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		ast.Inspect(parsed, func(node ast.Node) bool {
			call, ok := node.(*ast.CallExpr)
			if !ok {
				return true
			}
			selector, ok := call.Fun.(*ast.SelectorExpr)
			if !ok {
				return true
			}
			if pkg, ok := selector.X.(*ast.Ident); ok && pkg.Name == "zenity" && selector.Sel.Name == "Progress" {
				t.Errorf("%s uses zenity.Progress, whose label holds one short line and cannot show a code", name)
				return true
			}
			// zenity's own, or desktop.Dialogs' of the same name, which
			// internal/dialogs hands to zenity as they are: the prompts are
			// written where the program logic asks.
			if !fixed[selector.Sel.Name] || len(call.Args) == 0 {
				return true
			}
			text, ok := call.Args[0].(*ast.BasicLit)
			if !ok || text.Kind != token.STRING {
				return true
			}
			prompt, err := strconv.Unquote(text.Value)
			if err != nil {
				return true
			}
			checked++
			where := fmt.Sprintf("%s: %s", name, selector.Sel.Name)
			if strings.Contains(prompt, "\n") {
				t.Errorf("%s has a line break in its prompt; only the label's first line is shown", where)
			}
			if len([]rune(prompt)) > widest {
				t.Errorf("%s has a %d-character prompt; anything over %d is cut off", where, len([]rune(prompt)), widest)
			}
			return true
		})
	}
	if checked == 0 {
		t.Fatal("no dialog prompts were checked - has the helper stopped asking anything?")
	}
}

// TestDialogButtonsKeepTheirWindowsNames is the second half of the
// rule. zenity renames a message box's buttons after Windows has
// already sized them for "OK", "Cancel", "Yes" and "No", so a longer
// word is clipped: "Jse this folde" and "oose anothe" where "Use this
// folder" and "Choose another…" were meant. "Not now" fits only because
// it is about as wide as "Cancel".
//
// So the helper never renames a button. What each one does is said in
// the text above them, where there is room for it.
func TestDialogButtonsKeepTheirWindowsNames(t *testing.T) {
	root := helperRoot(t)
	fileSet := token.NewFileSet()
	for name, source := range goFiles(t, root) {
		// The one file that names buttons freely: Linux's and the Mac's,
		// where the zenity program and macOS's alerts size a button around
		// its name (Zenity.Ask). It is never built for Windows.
		if name == "internal/dialogs/named.go" {
			if !strings.HasPrefix(source, "//go:build linux || darwin\n") {
				t.Errorf("%s names dialog buttons and must be built for Linux and a Mac only", name)
			}
			continue
		}
		parsed, err := parser.ParseFile(fileSet, filepath.Join(root, name), nil, parser.SkipObjectResolution)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		ast.Inspect(parsed, func(node ast.Node) bool {
			call, ok := node.(*ast.CallExpr)
			if !ok {
				return true
			}
			selector, ok := call.Fun.(*ast.SelectorExpr)
			if !ok {
				return true
			}
			pkg, ok := selector.X.(*ast.Ident)
			if !ok || pkg.Name != "zenity" {
				return true
			}
			switch selector.Sel.Name {
			case "OKLabel", "CancelLabel":
				// Only internal/dialogs may name a button, and only with a
				// name Windows draws itself - for the zenity program, which
				// draws Yes and No under every question (Zenity.NameButtons).
				label := ""
				if len(call.Args) == 1 {
					if text, ok := call.Args[0].(*ast.BasicLit); ok && text.Kind == token.STRING {
						label, _ = strconv.Unquote(text.Value)
					}
				}
				if filepath.Dir(name) != "internal/dialogs" || (label != "OK" && label != "Cancel" && label != "Yes") {
					t.Errorf("%s renames a dialog button to %q; Windows has already sized it, so the new name is clipped", name, label)
				}
			case "ExtraButton":
				// A third button needs this option, but its label has to
				// stay the one Windows drew: "No".
				if len(call.Args) != 1 {
					return true
				}
				text, ok := call.Args[0].(*ast.BasicLit)
				if !ok || text.Kind != token.STRING {
					t.Errorf("%s: the extra button's label has to be the literal \"No\"", name)
					return true
				}
				if label, err := strconv.Unquote(text.Value); err != nil || label != "No" {
					t.Errorf("%s: the extra button is labelled %q; only \"No\" fits the button Windows drew", name, label)
				}
			}
			return true
		})
	}
}

// TestTheFileDescriptionIsTheProgramsName: Windows shows a program's
// FileDescription as its NAME - in Settings › Personalization › Taskbar ›
// Other system tray icons, where a tray icon is set always visible, and
// in Task Manager. A sentence there, "Opens OmniChest 3D models in the
// slicers on this computer", makes the helper hard to find in that list.
func TestTheFileDescriptionIsTheProgramsName(t *testing.T) {
	data, err := os.ReadFile(filepath.Join(helperRoot(t), "winres", "winres.json"))
	if err != nil {
		t.Fatal(err)
	}
	var resources struct {
		Version map[string]map[string]struct {
			Info map[string]map[string]string `json:"info"`
		} `json:"RT_VERSION"`
	}
	if err := json.Unmarshal(data, &resources); err != nil {
		t.Fatal(err)
	}
	if got := resources.Version["#1"]["0000"].Info["0409"]["FileDescription"]; got != "OmniChest 3D Helper" {
		t.Errorf("FileDescription is %q", got)
	}
}
