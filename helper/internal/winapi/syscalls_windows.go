//go:build windows

// Package winapi is every call into Windows the helper makes
// (architecture.md, "The helper"). It is the only package with
// Windows in it: everything above it is plain Go, and is tested on Linux.
package winapi

import (
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
)

var (
	user32   = windows.NewLazySystemDLL("user32.dll")
	shell32  = windows.NewLazySystemDLL("shell32.dll")
	kernel32 = windows.NewLazySystemDLL("kernel32.dll")
	mpr      = windows.NewLazySystemDLL("mpr.dll")
	ole32    = windows.NewLazySystemDLL("ole32.dll")

	procRegisterClassEx       = user32.NewProc("RegisterClassExW")
	procCreateWindowEx        = user32.NewProc("CreateWindowExW")
	procDefWindowProc         = user32.NewProc("DefWindowProcW")
	procDestroyWindow         = user32.NewProc("DestroyWindow")
	procGetMessage            = user32.NewProc("GetMessageW")
	procTranslateMessage      = user32.NewProc("TranslateMessage")
	procDispatchMessage       = user32.NewProc("DispatchMessageW")
	procPostQuitMessage       = user32.NewProc("PostQuitMessage")
	procPostMessage           = user32.NewProc("PostMessageW")
	procRegisterWindowMessage = user32.NewProc("RegisterWindowMessageW")
	procLoadImage             = user32.NewProc("LoadImageW")
	procDestroyIcon           = user32.NewProc("DestroyIcon")
	procGetSystemMetrics      = user32.NewProc("GetSystemMetrics")
	procCreatePopupMenu       = user32.NewProc("CreatePopupMenu")
	procAppendMenu            = user32.NewProc("AppendMenuW")
	procTrackPopupMenu        = user32.NewProc("TrackPopupMenu")
	procDestroyMenu           = user32.NewProc("DestroyMenu")
	procSetForegroundWindow   = user32.NewProc("SetForegroundWindow")
	// A reused Explorer window, found by its title and brought forward,
	// restored first when it is minimised.
	procGetWindowText = user32.NewProc("GetWindowTextW")
	procIsIconic      = user32.NewProc("IsIconic")
	procShowWindow    = user32.NewProc("ShowWindow")
	// What lets a window the helper opens reach the front
	// (foreground_windows.go).
	procSendInput                = user32.NewProc("SendInput")
	procAllowSetForegroundWindow = user32.NewProc("AllowSetForegroundWindow")
	procGetCursorPos             = user32.NewProc("GetCursorPos")
	procShellNotifyIcon          = shell32.NewProc("Shell_NotifyIconW")
	// A file shown selected in its folder (ShowFile). Both documented
	// since Windows XP; x/sys wraps neither.
	procILCreateFromPath           = shell32.NewProc("ILCreateFromPathW")
	procSHOpenFolderAndSelectItems = shell32.NewProc("SHOpenFolderAndSelectItems")
	// What frees the item ILCreateFromPathW made, held as the uintptr
	// it came back as.
	procCoTaskMemFree     = ole32.NewProc("CoTaskMemFree")
	procGetModuleHandle   = kernel32.NewProc("GetModuleHandleW")
	procWNetGetConnection = mpr.NewProc("WNetGetConnectionW")
	// x/sys wraps MultiByteToWideChar and not its opposite.
	procWideCharToMultiByte = kernel32.NewProc("WideCharToMultiByte")

	// Microsoft Store packages. Documented since Windows 8; x/sys wraps
	// none of them.
	procGetPackagesByPackageFamily = kernel32.NewProc("GetPackagesByPackageFamily")
	procGetPackagePathByFullName   = kernel32.NewProc("GetPackagePathByFullName")
	procCoCreateInstance           = ole32.NewProc("CoCreateInstance")
)

// Window messages and styles.
const (
	wmDestroy     = 0x0002
	wmClose       = 0x0010
	wmCommand     = 0x0111
	wmApp         = 0x8000
	wmTrayIcon    = wmApp + 1
	wmTrayRefresh = wmApp + 2
	wmTrayNotify  = wmApp + 3
	wmTrayQuit    = wmApp + 4

	wmContextMenu = 0x007B
	wmRButtonUp   = 0x0205
	wmLButtonUp   = 0x0202

	// The notify icon's own messages sit above WM_USER, not WM_APP.
	wmUser              = 0x0400
	ninSelect           = wmUser + 0
	ninKeySelect        = wmUser + 1
	ninBalloonUserClick = wmUser + 5

	swShow = 5

	smCXSmIcon = 49
	smCYSmIcon = 50
	smCXIcon   = 11
	smCYIcon   = 12

	imageIcon      = 1
	lrDefaultColor = 0x00000000
	lrShared       = 0x00008000

	mfString    = 0x0000
	mfGrayed    = 0x0001
	mfDisabled  = 0x0002
	mfChecked   = 0x0008
	mfPopup     = 0x0010
	mfSeparator = 0x0800

	tpmRightButton = 0x0002
	tpmReturnCmd   = 0x0100
	tpmNonNotify   = 0x0080
	tpmRightAlign  = 0x0008
	tpmBottomAlign = 0x0020
)

// Shell_NotifyIcon messages and flags.
const (
	nimAdd        = 0x00000000
	nimModify     = 0x00000001
	nimDelete     = 0x00000002
	nimSetVersion = 0x00000004

	nifMessage = 0x00000001
	nifIcon    = 0x00000002
	nifTip     = 0x00000004
	nifInfo    = 0x00000010
	nifShowTip = 0x00000080

	niifNone             = 0x00000000
	niifUser             = 0x00000004
	niifLargeIcon        = 0x00000020
	niifRespectQuietTime = 0x00000080

	notifyIconVersion4 = 4
)

// The active code page: what a program reading GetCommandLineA is
// handed its arguments in.
const cpACP = 0

// GetFinalPathNameByHandle flags, which x/sys does not name.
const (
	fileNameNormalized = 0x0
	volumeNameDOS      = 0x0
)

// notifyIconData is NOTIFYICONDATAW. On amd64 it is 976 bytes, and every
// field after szInfo depends on uTimeout and uVersion being one union
// member, not two fields - a mistake that silently moves the balloon
// title and flags.
type notifyIconData struct {
	CbSize            uint32
	_                 uint32
	HWnd              windows.HWND
	UID               uint32
	UFlags            uint32
	UCallbackMessage  uint32
	_                 uint32
	HIcon             windows.Handle
	SzTip             [128]uint16
	DwState           uint32
	DwStateMask       uint32
	SzInfo            [256]uint16
	UVersionOrTimeout uint32
	SzInfoTitle       [64]uint16
	DwInfoFlags       uint32
	GuidItem          windows.GUID
	HBalloonIcon      windows.Handle
}

// The struct's size is the first thing Windows checks, so it is checked
// here at build time instead of at run time on a user's machine.
var _ = [1]struct{}{}[unsafe.Sizeof(notifyIconData{})-976]

type wndClassEx struct {
	CbSize        uint32
	Style         uint32
	LpfnWndProc   uintptr
	CbClsExtra    int32
	CbWndExtra    int32
	HInstance     windows.Handle
	HIcon         windows.Handle
	HCursor       windows.Handle
	HbrBackground windows.Handle
	LpszMenuName  *uint16
	LpszClassName *uint16
	HIconSm       windows.Handle
}

type point struct{ X, Y int32 }

type msgStruct struct {
	HWnd    windows.HWND
	Message uint32
	WParam  uintptr
	LParam  uintptr
	Time    uint32
	Pt      point
	Private uint32
}

func utf16(s string) *uint16 {
	p, err := windows.UTF16PtrFromString(s)
	if err != nil {
		// A string with a NUL in it cannot reach Windows; an empty one can.
		p, _ = windows.UTF16PtrFromString("")
	}
	return p
}

func moduleHandle() windows.Handle {
	handle, _, _ := procGetModuleHandle.Call(0)
	return windows.Handle(handle)
}

func systemMetric(index int32) int32 {
	value, _, _ := procGetSystemMetrics.Call(uintptr(index))
	return int32(value)
}

func loadIconResource(name string, width, height int32) windows.Handle {
	handle, _, _ := procLoadImage.Call(
		uintptr(moduleHandle()),
		uintptr(unsafe.Pointer(utf16(name))),
		imageIcon,
		uintptr(width),
		uintptr(height),
		lrDefaultColor|lrShared,
	)
	return windows.Handle(handle)
}

func newCallback(fn func(hwnd windows.HWND, msg uint32, wParam, lParam uintptr) uintptr) uintptr {
	return syscall.NewCallback(func(hwnd windows.HWND, msg uint32, wParam, lParam uintptr) uintptr {
		return fn(hwnd, msg, wParam, lParam)
	})
}
