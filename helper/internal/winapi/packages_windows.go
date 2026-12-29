//go:build windows

package winapi

import (
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"runtime"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"

	"omnichest3d/helper/internal/cmdline"
	"omnichest3d/helper/internal/slicers"
)

// Microsoft Store programs.
//
// A Store install leaves nothing where the rest of this package looks:
// no uninstall entry, no App Paths entry, and a program inside
// C:\Program Files\WindowsApps that is not meant to be run from there.
// So it is found through the package family a recipe names, and started
// by Windows itself, by its app id.

const (
	errorSuccess            = 0
	errorInsufficientBuffer = 122

	clsctxLocalServer = 0x4
	activateNone      = 0 // AO_NONE

	// A manifest is a few kilobytes. The cap only stops a damaged file
	// from being read whole.
	maxManifest = 1 << 20
)

var (
	// CLSID_ApplicationActivationManager and IID_IApplicationActivationManager,
	// from shobjidl_core.h.
	clsidActivationManager = windows.GUID{Data1: 0x45BA127D, Data2: 0x10A8, Data3: 0x46EA,
		Data4: [8]byte{0x8A, 0xB7, 0x56, 0xEA, 0x90, 0x78, 0x94, 0x3C}}
	iidActivationManager = windows.GUID{Data1: 0x2E941141, Data2: 0x7F97, Data3: 0x4756,
		Data4: [8]byte{0xBA, 0x1D, 0x9D, 0xEC, 0xDE, 0x89, 0x4A, 0x3D}}

	rpcChangedMode = syscall.Errno(0x80010106) // RPC_E_CHANGED_MODE
	sFalse         = syscall.Errno(1)          // S_FALSE: COM was already initialised here
)

// activationManager is an IApplicationActivationManager as COM hands it
// over: a pointer to its table of methods, which is all a caller ever
// sees of a COM object. The memory is COM's, never Go's.
type activationManager struct {
	vtable *struct {
		queryInterface, addRef, release                           uintptr
		activateApplication, activateForFile, activateForProtocol uintptr
	}
}

// Packages lists the installed packages of one family for this user,
// each with its folder and its manifest.
func (System) Packages(family string) []slicers.Package {
	names := packagesOfFamily(family)
	out := make([]slicers.Package, 0, len(names))
	for _, name := range names {
		folder := packageFolder(name)
		if folder == "" {
			continue
		}
		out = append(out, slicers.Package{FullName: name, Folder: folder, Manifest: readManifest(folder)})
	}
	return out
}

// packagesOfFamily asks twice, the documented way: once for the sizes,
// once for the names. The names are read out of the string buffer rather
// than through the pointers the call also writes, so no pointer Windows
// made ever becomes a Go pointer.
func packagesOfFamily(family string) []string {
	name, err := windows.UTF16PtrFromString(family)
	if err != nil {
		return nil
	}
	var count, length uint32
	r, _, _ := procGetPackagesByPackageFamily.Call(uintptr(unsafe.Pointer(name)),
		uintptr(unsafe.Pointer(&count)), 0, uintptr(unsafe.Pointer(&length)), 0)
	if count == 0 || length == 0 || (r != errorSuccess && r != errorInsufficientBuffer) {
		return nil
	}
	pointers := make([]uintptr, count)
	buffer := make([]uint16, length)
	r, _, _ = procGetPackagesByPackageFamily.Call(uintptr(unsafe.Pointer(name)),
		uintptr(unsafe.Pointer(&count)), uintptr(unsafe.Pointer(&pointers[0])),
		uintptr(unsafe.Pointer(&length)), uintptr(unsafe.Pointer(&buffer[0])))
	if r != errorSuccess {
		return nil
	}
	var out []string
	start := 0
	for i, c := range buffer {
		if c != 0 {
			continue
		}
		if i > start && len(out) < int(count) {
			out = append(out, windows.UTF16ToString(buffer[start:i]))
		}
		start = i + 1
	}
	return out
}

func packageFolder(fullName string) string {
	name, err := windows.UTF16PtrFromString(fullName)
	if err != nil {
		return ""
	}
	var length uint32
	r, _, _ := procGetPackagePathByFullName.Call(uintptr(unsafe.Pointer(name)), uintptr(unsafe.Pointer(&length)), 0)
	if length == 0 || (r != errorSuccess && r != errorInsufficientBuffer) {
		return ""
	}
	buffer := make([]uint16, length)
	r, _, _ = procGetPackagePathByFullName.Call(uintptr(unsafe.Pointer(name)),
		uintptr(unsafe.Pointer(&length)), uintptr(unsafe.Pointer(&buffer[0])))
	if r != errorSuccess {
		return ""
	}
	return windows.UTF16ToString(buffer)
}

func readManifest(folder string) []byte {
	f, err := os.Open(filepath.Join(folder, "AppxManifest.xml"))
	if err != nil {
		return nil
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, maxManifest))
	if err != nil {
		return nil
	}
	return data
}

// Activate starts a Store program by its app id, with `args` as its
// command line - IApplicationActivationManager::ActivateApplication, the
// documented way to do exactly this. The arguments are quoted by
// cmdline.Join, the same algorithm os/exec uses for a desktop program, so
// the slicer receives the same list either way; no shell is involved.
//
// COM needs the calling thread for the length of the call, so the
// goroutine is pinned to it, and COM is set up and taken down around it.
func (System) Activate(appID string, args []string) error {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()

	switch err := windows.CoInitializeEx(0, windows.COINIT_MULTITHREADED); {
	case err == nil, errors.Is(err, sFalse):
		defer windows.CoUninitialize()
	case errors.Is(err, rpcChangedMode):
		// This thread already has COM, set up another way. It still works.
	default:
		return fmt.Errorf("COM could not be started: %w", err)
	}

	var manager *activationManager
	hr, _, _ := procCoCreateInstance.Call(
		uintptr(unsafe.Pointer(&clsidActivationManager)), 0, clsctxLocalServer,
		uintptr(unsafe.Pointer(&iidActivationManager)), uintptr(unsafe.Pointer(&manager)))
	if int32(hr) < 0 || manager == nil {
		return fmt.Errorf("Windows' app activation service did not start (0x%08X)", uint32(hr))
	}
	this := uintptr(unsafe.Pointer(manager))
	defer syscall.SyscallN(manager.vtable.release, this)

	id, err := windows.UTF16PtrFromString(appID)
	if err != nil {
		return err
	}
	line, err := windows.UTF16PtrFromString(cmdline.Join(args))
	if err != nil {
		return err
	}
	// As for a desktop slicer: the window comes to the front, not just the
	// taskbar.
	note := allowForeground()
	var pid uint32
	hr, _, _ = syscall.SyscallN(manager.vtable.activateApplication, this,
		uintptr(unsafe.Pointer(id)), uintptr(unsafe.Pointer(line)), activateNone, uintptr(unsafe.Pointer(&pid)))
	if int32(hr) < 0 {
		return fmt.Errorf("Windows could not start %s (0x%08X)", appID, uint32(hr))
	}
	slog.Info("started a Store slicer", "app", appID, "foreground", note)
	return nil
}
