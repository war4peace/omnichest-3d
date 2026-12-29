//go:build windows

package winapi

import (
	"sync"
	"sync/atomic"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

// Windows lets a program put a window in front of the one the user is
// working in only under conditions a tray helper answering the network
// never meets: it has to be the foreground program, have been started
// by it, or have received the last input event. The click was in the
// browser, so without this everything the helper opens would flash on
// the taskbar and stay behind. allowForeground meets the third
// condition and hands the right on; for a folder, bringForward also
// finds Explorer's new window and puts it in front. Both say what
// happened, for helper.log.

const (
	inputMouse = 0
	// ASFW_ANY: every process may set the foreground window.
	asfwAny = 0xFFFFFFFF

	explorerClass = "CabinetWClass"
	explorerWait  = 2 * time.Second
	explorerPoll  = 50 * time.Millisecond
	// How long a new window is waited for before the window already
	// showing the folder is looked for: Explorer reuses one at once, and
	// opens a new one in well under this.
	reuseAfter = 300 * time.Millisecond

	swRestore = 9
)

// behind is the tray's "Bring opened windows to the front", unticked
// (config.Config.OpenBehind). The zero value is the default: in front.
var behind atomic.Bool

// SetBringToFront says whether what the helper opens from now on comes
// to the front. The app sets it at start and whenever the tick changes.
func SetBringToFront(on bool) {
	behind.Store(!on)
}

// bringsToFront is the setting as it stands now.
func bringsToFront() bool {
	return !behind.Load()
}

// allowForeground earns the right to change the foreground window, then
// hands it to whichever process draws the next one: Explorer's shell, a
// slicer just started, or a running PrusaSlicer that --single-instance
// forwards to. The input is a mouse event with no movement and no
// buttons, which no window reacts to; it only makes this process the
// one that received the last input - a commonly used way past the lock.
// Windows refuses it when the window in front is elevated, which the
// note then says.
func allowForeground() string {
	if !bringsToFront() {
		return "left behind, as the tray menu is set"
	}
	input := mouseInput{Type: inputMouse}
	sent, _, sendErr := procSendInput.Call(1, uintptr(unsafe.Pointer(&input)), unsafe.Sizeof(input))
	allowed, _, allowErr := procAllowSetForegroundWindow.Call(asfwAny)
	note := "input accepted"
	if sent != 1 {
		note = "input refused (" + sendErr.Error() + ")"
	}
	if allowed != 0 {
		return note + ", foreground handed on"
	}
	return note + ", foreground not handed on (" + allowErr.Error() + ")"
}

// The EnumWindows callback is made once: windows.NewCallback never frees
// one, and a process may only ever have about two thousand.
var (
	enumOnce     sync.Once
	enumCallback uintptr
	enumMu       sync.Mutex
	enumFound    []uintptr
)

// explorerWindows lists the visible Explorer windows open right now.
func explorerWindows() []uintptr {
	enumOnce.Do(func() {
		enumCallback = windows.NewCallback(func(hwnd windows.HWND, _ uintptr) uintptr {
			if windows.IsWindowVisible(hwnd) && windowClass(hwnd) == explorerClass {
				enumFound = append(enumFound, uintptr(hwnd))
			}
			return 1 // go on to the next window
		})
	})
	enumMu.Lock()
	defer enumMu.Unlock()
	enumFound = nil
	_ = windows.EnumWindows(enumCallback, nil)
	return append([]uintptr(nil), enumFound...)
}

func windowClass(hwnd windows.HWND) string {
	var buf [64]uint16
	n, err := windows.GetClassName(hwnd, &buf[0], int32(len(buf)))
	if err != nil || n <= 0 {
		return ""
	}
	return windows.UTF16ToString(buf[:n])
}

// bringForward waits for an Explorer window that was not open `before`
// and puts it in front, using the right allowForeground earned: the
// window may be drawn after the right it handed on has lapsed. When none
// has appeared by reuseAfter, Explorer has shown `folder` in a window
// already showing it, and that one is brought forward instead - restored
// first if it is minimised.
func bringForward(before []uintptr, folder string) string {
	seen := make(map[uintptr]bool, len(before))
	for _, hwnd := range before {
		seen[hwnd] = true
	}
	start := time.Now()
	for deadline := start.Add(explorerWait); time.Now().Before(deadline); time.Sleep(explorerPoll) {
		open := explorerWindows()
		if hwnd := newWindow(seen, open); hwnd != 0 {
			if ok, _, _ := procSetForegroundWindow.Call(hwnd); ok != 0 {
				return "the new Explorer window was brought forward"
			}
			return "the new Explorer window was found, but Windows kept it back"
		}
		if time.Since(start) < reuseAfter {
			continue
		}
		if hwnd := reusedWindow(open, windowTitle, folder); hwnd != 0 {
			if iconic, _, _ := procIsIconic.Call(hwnd); iconic != 0 {
				procShowWindow.Call(hwnd, swRestore)
			}
			if ok, _, _ := procSetForegroundWindow.Call(hwnd); ok != 0 {
				return "the Explorer window already showing it was brought forward"
			}
			return "the Explorer window already showing it was found, but Windows kept it back"
		}
	}
	return "no new Explorer window appeared within 2 s, and none showing the folder was found"
}

// windowTitle is a window's title, as its title bar and the taskbar show it.
func windowTitle(hwnd uintptr) string {
	var buf [512]uint16
	n, _, _ := procGetWindowText.Call(hwnd, uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	if n == 0 {
		return ""
	}
	return windows.UTF16ToString(buf[:n])
}
