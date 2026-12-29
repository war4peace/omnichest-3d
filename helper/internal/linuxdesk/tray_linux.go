//go:build linux

package linuxdesk

import (
	"context"
	"fmt"
	"log/slog"
	"os"
	"sync"
	"time"

	"fyne.io/systray"
	"github.com/godbus/dbus/v5"

	"omnichest3d/helper/internal/desktop"
)

// The tray is a StatusNotifierItem through fyne.io/systray, measured on GNOME
// under Wayland. Its menu is not asked for when it opens, as Windows' is: the
// desktop holds a copy, so the helper keeps that copy in step with what the
// menu would say now - every second, after every click, and whenever the icon
// changes - changing words, greys and actions in place, and drawing it again
// only when its shape changes (shape).

// refreshEvery is how often the menu is compared with what it should say.
const refreshEvery = time.Second

// pictureChecks is how many refreshes, a second apart, may set the
// item's picture again before the helper stops asking whether the
// desktop can see it (pictureHeld).
const pictureChecks = 30

// entry is one item as the desktop holds it, and what clicking it does.
type entry struct {
	item     *systray.MenuItem // nil for a separator
	label    string
	disabled bool
	do       func()
	children []*entry
}

type tray struct {
	icons   map[desktop.Icon][]byte
	notices *notifier

	mu       sync.Mutex
	ready    bool
	title    string
	icon     desktop.Icon
	shown    desktop.Icon
	tooltip  string
	tipShown string
	// published is whether the item's picture has been seen on the bus
	// with pixels in it, and checks how often that was asked.
	published bool
	checks    int
	menu      func() []desktop.MenuItem
	entries   []*entry
	shape     string
	// generation is closed when the menu is drawn again, which ends the
	// goroutines waiting on the old items' clicks.
	generation chan struct{}

	nudge    chan struct{}
	quit     chan struct{}
	quitOnce sync.Once
}

func newTray(icons map[desktop.Icon][]byte, notices *notifier) *tray {
	return &tray{
		icons:   icons,
		notices: notices,
		shown:   -1,
		nudge:   make(chan struct{}, 1),
		quit:    make(chan struct{}),
	}
}

// Run shows the icon and returns once Quit is called.
func (t *tray) Run(title string, menu func() []desktop.MenuItem, clicked func()) error {
	t.mu.Lock()
	t.menu = menu
	t.mu.Unlock()
	t.notices.setClicked(clicked)
	select {
	case <-t.quit:
		return nil
	default:
	}
	systray.Run(func() {
		systray.SetTitle(title)
		t.mu.Lock()
		t.ready = true
		t.title = title
		t.mu.Unlock()
		t.refresh()
		go t.keepInStep()
	}, nil)
	return nil
}

// republish sets the item's picture, title and tooltip again until the
// desktop can see the picture. fyne.io/systray starts the ready function
// while it is still putting the item on the bus, and what is set in
// between is kept but never published: at a login under GNOME on the
// test desktop the item came up with a picture of 0 by 0 pixels, and the
// top bar showed nothing at all. Asked of the bus, so it stops once the
// picture is there; and only so often, in case the library one day
// names the item otherwise. Called with t.mu held.
func (t *tray) republish() {
	if t.published || t.checks >= pictureChecks {
		return
	}
	t.checks++
	held, err := pictureHeld()
	if err == nil && held {
		t.published = true
		return
	}
	// Not on the bus yet is the first second of every start; on the bus
	// with no picture is the race this is here for.
	if err == nil {
		slog.Info("the tray's picture was published empty; setting it again", "refresh", t.checks)
	}
	if icon := t.icons[t.shown]; len(icon) > 0 {
		systray.SetIcon(icon)
	}
	systray.SetTitle(t.title)
	systray.SetTooltip(t.tooltip)
}

// pictureHeld reads the item's picture as the desktop does, from the
// name fyne.io/systray gives it, over the helper's own connection.
func pictureHeld() (bool, error) {
	conn, err := bus()
	if err != nil {
		return false, err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	var picture dbus.Variant
	err = conn.Object(fmt.Sprintf("org.kde.StatusNotifierItem-%d-1", os.Getpid()), "/StatusNotifierItem").
		CallWithContext(ctx, "org.freedesktop.DBus.Properties.Get", 0, "org.kde.StatusNotifierItem", "IconPixmap").
		Store(&picture)
	if err != nil {
		return false, err
	}
	return hasPixels(picture.Value()), nil
}

func (t *tray) keepInStep() {
	ticker := time.NewTicker(refreshEvery)
	defer ticker.Stop()
	for {
		select {
		case <-t.quit:
			return
		case <-ticker.C:
		case <-t.nudge:
		}
		t.refresh()
	}
}

// later asks for the menu to be brought into step soon, from anywhere.
func (t *tray) later() {
	select {
	case t.nudge <- struct{}{}:
	default:
	}
}

// refresh brings the icon, the tooltip and the menu into step. Only
// keepInStep calls it once the tray is up, so two never overlap; the
// menu is asked for outside the lock, since it takes the app's.
func (t *tray) refresh() {
	t.mu.Lock()
	menu, ready := t.menu, t.ready
	t.mu.Unlock()
	if !ready || menu == nil {
		return
	}
	items := menu()

	t.mu.Lock()
	defer t.mu.Unlock()
	if t.icon != t.shown {
		if icon := t.icons[t.icon]; len(icon) > 0 {
			systray.SetIcon(icon)
		}
		t.shown = t.icon
	}
	if t.tooltip != t.tipShown {
		systray.SetTooltip(t.tooltip)
		t.tipShown = t.tooltip
	}
	t.republish()
	if now := shape(items); now == t.shape && t.entries != nil {
		t.update(t.entries, items)
		return
	}
	t.shape = shape(items)
	if t.generation != nil {
		close(t.generation)
	}
	systray.ResetMenu()
	t.generation = make(chan struct{})
	t.entries = t.add(nil, items, t.generation)
}

// add draws `items` under `parent`, or at the top for nil.
func (t *tray) add(parent *systray.MenuItem, items []desktop.MenuItem, generation chan struct{}) []*entry {
	entries := make([]*entry, 0, len(items))
	for _, item := range items {
		if item.Separator {
			if parent == nil {
				systray.AddSeparator()
			} else {
				parent.AddSeparator()
			}
			entries = append(entries, &entry{})
			continue
		}
		label := menuLabel(item.Label)
		var drawn *systray.MenuItem
		switch {
		case parent == nil && item.Checked:
			drawn = systray.AddMenuItemCheckbox(label, "", true)
		case parent == nil:
			drawn = systray.AddMenuItem(label, "")
		case item.Checked:
			drawn = parent.AddSubMenuItemCheckbox(label, "", true)
		default:
			drawn = parent.AddSubMenuItem(label, "")
		}
		if item.Disabled {
			drawn.Disable()
		}
		e := &entry{item: drawn, label: item.Label, disabled: item.Disabled, do: item.Do}
		if len(item.Children) > 0 {
			e.children = t.add(drawn, item.Children, generation)
		}
		entries = append(entries, e)
		go t.clicks(e, generation)
	}
	return entries
}

// update changes the words, the greys and the actions of a menu of the
// same shape, in place.
func (t *tray) update(entries []*entry, items []desktop.MenuItem) {
	for i, item := range items {
		e := entries[i]
		if e.item == nil {
			continue
		}
		if item.Label != e.label {
			e.item.SetTitle(menuLabel(item.Label))
			e.label = item.Label
		}
		if item.Disabled != e.disabled {
			if item.Disabled {
				e.item.Disable()
			} else {
				e.item.Enable()
			}
			e.disabled = item.Disabled
		}
		e.do = item.Do
		if len(item.Children) > 0 {
			t.update(e.children, item.Children)
		}
	}
}

// clicks runs an item's action each time it is clicked, on a goroutine
// of its own, as desktop.MenuItem says, and brings the menu into step
// after it.
func (t *tray) clicks(e *entry, generation chan struct{}) {
	for {
		select {
		case <-generation:
			return
		case <-t.quit:
			return
		case <-e.item.ClickedCh:
			t.mu.Lock()
			do := e.do
			t.mu.Unlock()
			if do != nil {
				go func() {
					do()
					t.later()
				}()
			}
			t.later()
		}
	}
}

func (t *tray) SetState(icon desktop.Icon, tooltip string) {
	t.mu.Lock()
	t.icon, t.tooltip = icon, tooltip
	t.mu.Unlock()
	t.later()
}

func (t *tray) Notify(title, text string) { t.notices.show(title, text, nil) }

func (t *tray) NotifyThen(title, text string, click func()) { t.notices.show(title, text, click) }

func (t *tray) Quit() {
	t.quitOnce.Do(func() {
		close(t.quit)
		systray.Quit()
	})
}

func (t *tray) Quitting() <-chan struct{} { return t.quit }
