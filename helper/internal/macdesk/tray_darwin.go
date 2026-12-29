//go:build darwin

package macdesk

import (
	"log/slog"
	"sync"
	"time"

	"fyne.io/systray"

	"omnichest3d/helper/internal/desktop"
)

// The tray is a status item in the menu bar through fyne.io/systray, measured
// on the test Mac. As on Linux, the system holds a copy of the menu, so the
// helper keeps that copy in step with what the menu would say now: every
// second, as the menu opens, after every click and whenever the icon changes;
// words, greys, ticks and actions change in place, and it is drawn again only
// when its shape does (shape). The way linuxdesk's tray does it, copied, so the
// Linux build is not changed by the Mac's.

// refreshEvery is how often the menu is compared with what it should say.
const refreshEvery = time.Second

// entry is one item as the menu bar holds it, and what clicking it does.
type entry struct {
	item     *systray.MenuItem // nil for a separator
	label    string
	disabled bool
	checked  bool
	do       func()
	children []*entry
}

type tray struct {
	icons map[desktop.Icon][]byte

	mu       sync.Mutex
	ready    bool
	icon     desktop.Icon
	shown    desktop.Icon
	tooltip  string
	tipShown string
	menu     func() []desktop.MenuItem
	entries  []*entry
	shape    string
	// generation is closed when the menu is drawn again, which ends the
	// goroutines waiting on the old items' clicks.
	generation chan struct{}

	// noticesState is whether notifications can be shown yet
	// (startNotifications), and pending those asked for before.
	noticesState int
	pending      []pendingNotice

	nudge    chan struct{}
	quit     chan struct{}
	quitOnce sync.Once
}

// Whether macOS has been asked for the helper's notifications yet.
const (
	noticesNotYet = iota
	noticesOn
	noticesOff
)

// pendingNotice is a notification asked for before macOS was.
type pendingNotice struct {
	title, text string
	click       func()
}

func newTray(icons map[desktop.Icon][]byte) *tray {
	return &tray{
		icons: icons,
		shown: -1,
		nudge: make(chan struct{}, 1),
		quit:  make(chan struct{}),
	}
}

// Run shows the icon and returns once Quit is called. No title: on a Mac
// it is drawn as text beside the icon (measured), where Windows and
// Linux keep it for the tooltip. `clicked` is what a notification shown
// with no click of its own does when clicked, as on Windows and Linux.
// Only the copy that runs the helper runs the tray, so only it asks macOS
// for notifications, once the menu bar is up: not the downloaded copy
// that installs it, nor an update's.
func (t *tray) Run(title string, menu func() []desktop.MenuItem, clicked func()) error {
	t.mu.Lock()
	t.menu = menu
	t.mu.Unlock()
	notices.setPlain(clicked)
	select {
	case <-t.quit:
		return nil
	default:
	}
	systray.Run(func() {
		t.mu.Lock()
		t.ready = true
		t.mu.Unlock()
		t.refresh()
		t.startNotifications()
		go t.keepInStep()
	}, nil)
	return nil
}

// startNotifications asks macOS for the helper's notifications (the
// first time it asks the person: Options, Allow) and shows those asked
// for before it could.
func (t *tray) startNotifications() {
	on := startNotices()
	t.mu.Lock()
	pending := t.pending
	t.pending = nil
	t.noticesState = noticesOff
	if on {
		t.noticesState = noticesOn
	}
	t.mu.Unlock()
	if !on {
		slog.Warn("notifications are not shown: macOS knows this program as no app")
		return
	}
	for _, n := range pending {
		showNotice(notices.add(n.click), n.title, n.text)
	}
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
		case <-systray.TrayOpenedCh:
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
		if parent == nil {
			drawn = systray.AddMenuItemCheckbox(label, "", item.Checked)
		} else {
			drawn = parent.AddSubMenuItemCheckbox(label, "", item.Checked)
		}
		if item.Disabled {
			drawn.Disable()
		}
		e := &entry{item: drawn, label: item.Label, disabled: item.Disabled, checked: item.Checked, do: item.Do}
		if len(item.Children) > 0 {
			e.children = t.add(drawn, item.Children, generation)
		}
		entries = append(entries, e)
		go t.clicks(e, generation)
	}
	return entries
}

// update changes the words, the greys, the ticks and the actions of a
// menu of the same shape, in place.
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
		if item.Checked != e.checked {
			if item.Checked {
				e.item.Check()
			} else {
				e.item.Uncheck()
			}
			e.checked = item.Checked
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

// Notify shows a notification through macOS's notification service
// (notify_darwin.go), and writes it to the log, as it was all the Mac
// helper did with one before: macOS shows it only once the person has
// allowed the helper's, and what they must see is in the menu or a
// dialog all the same.
func (t *tray) Notify(title, text string) { t.NotifyThen(title, text, nil) }

// NotifyThen shows one that runs `click` when it is clicked, instead of
// Run's `clicked`.
func (t *tray) NotifyThen(title, text string, click func()) {
	slog.Info("a notification", "title", title, "text", text)
	t.mu.Lock()
	switch t.noticesState {
	case noticesNotYet:
		if len(t.pending) < noticesKept {
			t.pending = append(t.pending, pendingNotice{title: title, text: text, click: click})
		}
		t.mu.Unlock()
		return
	case noticesOff:
		t.mu.Unlock()
		return
	}
	t.mu.Unlock()
	showNotice(notices.add(click), title, text)
}

func (t *tray) Quit() {
	t.quitOnce.Do(func() {
		close(t.quit)
		systray.Quit()
	})
}

func (t *tray) Quitting() <-chan struct{} { return t.quit }
