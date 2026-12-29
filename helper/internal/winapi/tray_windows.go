//go:build windows

package winapi

import (
	"errors"
	"sync"
	"unsafe"

	"golang.org/x/sys/windows"
)

// Resource names of the icons, as winres/winres.json embeds them.
var iconResources = map[Icon]string{
	IconNormal:       "APP",
	IconAttention:    "ATTENTION",
	IconBusy:         "BUSY",
	IconPrinting:     "PRINTING",
	IconBusyPrinting: "BUSY_PRINTING",

	IconWarning:             "WARNING",
	IconBusyWarning:         "BUSY_WARNING",
	IconPrintingWarning:     "PRINTING_WARNING",
	IconBusyPrintingWarning: "BUSY_PRINTING_WARNING",
}

// Tray is the notification-area icon: one icon, its tooltip, its
// balloons, and the menu it opens.
//
// Everything Windows is told happens on the one thread that runs the
// message loop. Other goroutines change the state behind a lock and post
// a message, which is the only safe way to reach a window from
// elsewhere.
type Tray struct {
	// Menu is asked for the menu each time one is opened, so it always
	// shows the state as it is now.
	Menu func() []MenuItem
	// OnBalloonClick runs when a balloon itself is clicked, unless the
	// balloon was shown with a click of its own (NotifyThen).
	OnBalloonClick func()

	mu      sync.Mutex
	tooltip string
	icon    Icon
	pending []balloon
	// shownClick is the click of the balloon shown last, nil for one
	// shown by Notify. Windows says a balloon was clicked, not which:
	// each shown replaces the one before, so it is the last one.
	shownClick  func()
	hwnd        windows.HWND
	taskbarMsg  uint32
	nextCommand uintptr
	commands    map[uintptr]func()
	quit        chan struct{}
	quitOnce    sync.Once
}

type balloon struct {
	title, text string
	click       func()
}

// NewTray prepares the tray. Run starts it.
func NewTray() *Tray {
	return &Tray{commands: map[uintptr]func(){}, quit: make(chan struct{})}
}

const className = "OmniChest3DHelperTray"

// Run creates the window and the icon, and handles messages until Quit.
// It must be called on the main goroutine, which main locks to its
// thread: a window belongs to the thread that made it.
func (t *Tray) Run(title string) error {
	class := wndClassEx{
		CbSize:        uint32(unsafe.Sizeof(wndClassEx{})),
		LpfnWndProc:   newCallback(t.wndProc),
		HInstance:     moduleHandle(),
		LpszClassName: utf16(className),
	}
	if atom, _, err := procRegisterClassEx.Call(uintptr(unsafe.Pointer(&class))); atom == 0 {
		return err
	}
	hwnd, _, err := procCreateWindowEx.Call(
		0,
		uintptr(unsafe.Pointer(utf16(className))),
		uintptr(unsafe.Pointer(utf16(title))),
		0, 0, 0, 0, 0, 0, 0,
		uintptr(moduleHandle()),
		0,
	)
	if hwnd == 0 {
		return err
	}
	t.mu.Lock()
	t.hwnd = windows.HWND(hwnd)
	t.mu.Unlock()

	// Explorer sends this to every window when it restarts, and an icon
	// that does not come back then is gone until the helper is restarted.
	taskbar, _, _ := procRegisterWindowMessage.Call(uintptr(unsafe.Pointer(utf16("TaskbarCreated"))))
	t.taskbarMsg = uint32(taskbar)

	t.addIcon()
	defer t.removeIcon()

	var message msgStruct
	for {
		got, _, _ := procGetMessage.Call(uintptr(unsafe.Pointer(&message)), 0, 0, 0)
		if int32(got) <= 0 {
			return nil
		}
		procTranslateMessage.Call(uintptr(unsafe.Pointer(&message)))
		procDispatchMessage.Call(uintptr(unsafe.Pointer(&message)))
	}
}

// SetState changes the icon and its tooltip. Safe from any goroutine.
// The same again changes nothing: what the server is doing is asked every
// 3 s while a task runs, and most answers leave the tooltip as it was.
func (t *Tray) SetState(icon Icon, tooltip string) {
	t.mu.Lock()
	if t.icon == icon && t.tooltip == tooltip {
		t.mu.Unlock()
		return
	}
	t.icon, t.tooltip = icon, tooltip
	hwnd := t.hwnd
	t.mu.Unlock()
	if hwnd != 0 {
		procPostMessage.Call(uintptr(hwnd), wmTrayRefresh, 0, 0)
	}
}

// Notify shows a balloon. Safe from any goroutine.
func (t *Tray) Notify(title, text string) {
	t.NotifyThen(title, text, nil)
}

// NotifyThen shows a balloon that runs `click` when it is clicked,
// instead of OnBalloonClick: a failed task's opens that task's page.
// Safe from any goroutine.
func (t *Tray) NotifyThen(title, text string, click func()) {
	t.mu.Lock()
	t.pending = append(t.pending, balloon{title, text, click})
	hwnd := t.hwnd
	t.mu.Unlock()
	if hwnd != 0 {
		procPostMessage.Call(uintptr(hwnd), wmTrayNotify, 0, 0)
	}
}

// Quit ends Run. Safe from any goroutine, and safe twice.
func (t *Tray) Quit() {
	t.mu.Lock()
	hwnd := t.hwnd
	t.mu.Unlock()
	t.quitOnce.Do(func() { close(t.quit) })
	if hwnd != 0 {
		procPostMessage.Call(uintptr(hwnd), wmTrayQuit, 0, 0)
	}
}

// Quitting is closed once Quit has been called.
func (t *Tray) Quitting() <-chan struct{} { return t.quit }

func (t *Tray) wndProc(hwnd windows.HWND, msg uint32, wParam, lParam uintptr) uintptr {
	switch {
	case msg == wmTrayIcon:
		switch uint32(lParam & 0xFFFF) {
		case wmContextMenu, wmRButtonUp, ninSelect, ninKeySelect, wmLButtonUp:
			t.showMenu(hwnd)
		case ninBalloonUserClick:
			t.mu.Lock()
			click := t.shownClick
			t.mu.Unlock()
			if click == nil {
				click = t.OnBalloonClick
			}
			if click != nil {
				go click()
			}
		}
		return 0
	case msg == wmTrayRefresh:
		t.modifyIcon()
		return 0
	case msg == wmTrayNotify:
		t.showBalloon()
		return 0
	case msg == wmTrayQuit, msg == wmClose:
		procDestroyWindow.Call(uintptr(hwnd))
		return 0
	case msg == wmDestroy:
		procPostQuitMessage.Call(0)
		return 0
	case t.taskbarMsg != 0 && msg == t.taskbarMsg:
		t.addIcon()
		return 0
	}
	result, _, _ := procDefWindowProc.Call(uintptr(hwnd), uintptr(msg), wParam, lParam)
	return result
}

func (t *Tray) iconData(flags uint32) notifyIconData {
	t.mu.Lock()
	defer t.mu.Unlock()
	data := notifyIconData{
		CbSize:           uint32(unsafe.Sizeof(notifyIconData{})),
		HWnd:             t.hwnd,
		UID:              1,
		UFlags:           flags,
		UCallbackMessage: wmTrayIcon,
	}
	if flags&nifIcon != 0 {
		data.HIcon = loadIconResource(iconResources[t.icon], systemMetric(smCXSmIcon), systemMetric(smCYSmIcon))
	}
	if flags&nifTip != 0 {
		// Its lines kept apart: the connection, then a line a task.
		copyLines(data.SzTip[:], t.tooltip)
	}
	return data
}

func (t *Tray) addIcon() {
	data := t.iconData(nifMessage | nifIcon | nifTip | nifShowTip)
	procShellNotifyIcon.Call(nimAdd, uintptr(unsafe.Pointer(&data)))
	version := t.iconData(0)
	version.UVersionOrTimeout = notifyIconVersion4
	procShellNotifyIcon.Call(nimSetVersion, uintptr(unsafe.Pointer(&version)))
}

func (t *Tray) modifyIcon() {
	data := t.iconData(nifIcon | nifTip | nifShowTip)
	procShellNotifyIcon.Call(nimModify, uintptr(unsafe.Pointer(&data)))
}

func (t *Tray) removeIcon() {
	data := t.iconData(0)
	procShellNotifyIcon.Call(nimDelete, uintptr(unsafe.Pointer(&data)))
}

func (t *Tray) showBalloon() {
	t.mu.Lock()
	if len(t.pending) == 0 {
		t.mu.Unlock()
		return
	}
	next := t.pending[0]
	t.pending = t.pending[1:]
	t.shownClick = next.click
	t.mu.Unlock()

	data := t.iconData(nifInfo | nifIcon)
	copyUTF16(data.SzInfo[:], next.text)
	copyUTF16(data.SzInfoTitle[:], next.title)
	data.DwInfoFlags = niifUser | niifLargeIcon | niifRespectQuietTime
	data.HBalloonIcon = loadIconResource(iconResources[IconNormal], systemMetric(smCXIcon), systemMetric(smCYIcon))
	procShellNotifyIcon.Call(nimModify, uintptr(unsafe.Pointer(&data)))
}

// showMenu builds the menu from the state as it is now, shows it, and
// throws it away again. Nothing is kept between clicks, so a rescan or a
// new pairing needs no bookkeeping here.
func (t *Tray) showMenu(hwnd windows.HWND) {
	if t.Menu == nil {
		return
	}
	items := t.Menu()
	t.mu.Lock()
	t.commands = map[uintptr]func(){}
	t.nextCommand = 1
	t.mu.Unlock()

	menu, _, _ := procCreatePopupMenu.Call()
	if menu == 0 {
		return
	}
	defer procDestroyMenu.Call(menu)
	t.appendItems(menu, items)

	var where point
	procGetCursorPos.Call(uintptr(unsafe.Pointer(&where)))
	// Windows wants the window in front, or the menu stays open after
	// the click goes elsewhere.
	procSetForegroundWindow.Call(uintptr(hwnd))
	chosen, _, _ := procTrackPopupMenu.Call(
		menu,
		tpmRightButton|tpmReturnCmd|tpmNonNotify,
		uintptr(where.X), uintptr(where.Y),
		0, uintptr(hwnd), 0,
	)
	procPostMessage.Call(uintptr(hwnd), 0, 0, 0)
	if chosen == 0 {
		return
	}
	t.mu.Lock()
	action := t.commands[chosen]
	t.mu.Unlock()
	if action != nil {
		go action()
	}
}

func (t *Tray) appendItems(menu uintptr, items []MenuItem) {
	for _, item := range items {
		switch {
		case item.Separator:
			procAppendMenu.Call(menu, mfSeparator, 0, 0)
		case len(item.Children) > 0:
			child, _, _ := procCreatePopupMenu.Call()
			if child == 0 {
				continue
			}
			t.appendItems(child, item.Children)
			flags := uintptr(mfPopup)
			if item.Disabled {
				flags |= mfGrayed
			}
			procAppendMenu.Call(menu, flags, child, uintptr(unsafe.Pointer(utf16(menuLabel(item.Label)))))
		default:
			flags := uintptr(mfString)
			if item.Checked {
				flags |= mfChecked
			}
			if item.Disabled || item.Do == nil {
				flags |= mfGrayed | mfDisabled
			}
			t.mu.Lock()
			id := t.nextCommand
			t.nextCommand++
			if item.Do != nil {
				t.commands[id] = item.Do
			}
			t.mu.Unlock()
			procAppendMenu.Call(menu, flags, id, uintptr(unsafe.Pointer(utf16(menuLabel(item.Label)))))
		}
	}
}

// ErrNoTray is returned when the tray could not be created at all.
var ErrNoTray = errors.New("the notification area could not be reached")
