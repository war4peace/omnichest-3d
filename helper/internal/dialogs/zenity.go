// Package dialogs is the helper's windows that tell and ask, through
// github.com/ncruces/zenity: Windows' own message boxes and pickers on
// Windows, the `zenity` program on Linux, and Apple's scripting tool on a Mac.
// It is desktop.Dialogs for every platform, which is why it is a package of
// its own rather than part of one platform's.
//
// guard's tests hold the rules these windows taught: a fixed-size
// dialog's prompt is one short line, and a button keeps the name Windows
// sized it for.
package dialogs

import (
	"context"
	"errors"
	"strings"

	"github.com/ncruces/zenity"

	"omnichest3d/helper/internal/desktop"
)

// Zenity is desktop.Dialogs.
type Zenity struct {
	// Title is every window's title: the helper's name.
	Title string
	// Programs are the file patterns Add a slicer's picker offers,
	// "*.exe" on Windows; none lets any file be picked.
	Programs []string
	// NameButtons gives a question the buttons its text names. Windows'
	// message box draws OK and Cancel, or Yes, No and Cancel, by itself, and
	// renaming one there clips it; the zenity program draws Yes and No for
	// every question, under text that says "OK - install it. Cancel - do
	// nothing.". Set on Linux and on a Mac, whose alerts size a button around
	// any name too.
	NameButtons bool
}

var _ desktop.Dialogs = Zenity{}

func (z Zenity) Info(text string) {
	_ = zenity.Info(text, zenity.Title(z.Title))
}

func (z Zenity) Warning(text string) {
	_ = zenity.Warning(text, zenity.Title(z.Title))
}

func (z Zenity) Error(text string) {
	_ = zenity.Error(text, zenity.Title(z.Title))
}

// InfoUntil is a message box, not one of zenity's own dialogs: those
// have a fixed-width single-line label on Windows, which cut the
// pairing code off the end of the first version. A message box sizes
// itself around the text and keeps the line breaks, and zenity closes it
// when the context is cancelled.
func (z Zenity) InfoUntil(ctx context.Context, text string) {
	_ = zenity.Info(text, zenity.Title(z.Title), zenity.Context(ctx))
}

func (z Zenity) Question(text string) bool {
	options := []zenity.Option{zenity.Title(z.Title)}
	if z.NameButtons {
		options = append(options, zenity.OKLabel("OK"), zenity.CancelLabel("Cancel"))
	}
	return zenity.Question(text, options...) == nil
}

// YesNoCancel keeps the extra button's own name, "No": renaming one
// makes Windows clip it.
func (z Zenity) YesNoCancel(text string) desktop.Answer {
	options := []zenity.Option{zenity.Title(z.Title), zenity.ExtraButton("No")}
	if z.NameButtons {
		options = append(options, zenity.OKLabel("Yes"), zenity.CancelLabel("Cancel"))
	}
	switch err := zenity.Question(text, options...); {
	case err == nil:
		return desktop.Yes
	case errors.Is(err, zenity.ErrExtraButton):
		return desktop.No
	default:
		return desktop.Cancelled
	}
}

// Ask names its buttons for what they do where the desktop draws them
// (NameButtons, Linux and a Mac: namedButtons); Windows' message box
// keeps OK, No and Cancel, which its text explains.
func (z Zenity) Ask(text, ok, extra, cancel string) desktop.Answer {
	options := []zenity.Option{zenity.Title(z.Title)}
	if z.NameButtons {
		options = append(options, namedButtons(ok, extra, cancel)...)
	} else if extra != "" {
		options = append(options, zenity.ExtraButton("No"))
	}
	switch err := zenity.Question(text, options...); {
	case err == nil:
		return desktop.Yes
	case errors.Is(err, zenity.ErrExtraButton):
		return desktop.No
	default:
		return desktop.Cancelled
	}
}

func (z Zenity) Entry(prompt, text string) (string, bool) {
	typed, err := zenity.Entry(prompt, zenity.Title(z.Title), zenity.EntryText(text))
	return typed, err == nil
}

func (z Zenity) List(prompt string, items []string, chosen string) (string, bool) {
	picked, err := zenity.List(prompt, items,
		zenity.Title(z.Title), zenity.DefaultItems(chosen), zenity.DisallowEmpty())
	return picked, err == nil
}

func (z Zenity) ListMultiple(prompt string, items []string, chosen []string) ([]string, bool) {
	picked, err := zenity.ListMultiple(prompt, items,
		zenity.Title(z.Title), zenity.CheckList(), zenity.DefaultItems(chosen...))
	return picked, err == nil
}

func (z Zenity) ChooseFolder(title, start string) (string, bool) {
	picked, err := zenity.SelectFile(zenity.Title(title), zenity.Directory(), zenity.Filename(start))
	return picked, err == nil && strings.TrimSpace(picked) != ""
}

func (z Zenity) ChooseProgram(title string) (string, bool) {
	options := []zenity.Option{zenity.Title(title)}
	if len(z.Programs) > 0 {
		options = append(options, zenity.FileFilter{Name: "Programs", Patterns: z.Programs, CaseFold: true})
	}
	picked, err := zenity.SelectFile(options...)
	return picked, err == nil && picked != ""
}
