//go:build windows

package winapi

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
)

// The helper's entry in the Start menu, so that after Quit it starts
// again the way any program does.
//
// A .lnk is made by Windows' own shortcut object, through COM - the
// pattern Activate follows for the Store's activation service: a pointer
// to a table of methods in COM's order, called with SyscallN.

const clsctxInprocServer = 0x1

var (
	// CLSID_ShellLink, IID_IShellLinkW and IID_IPersistFile, from
	// shobjidl_core.h and objidl.h.
	clsidShellLink = windows.GUID{Data1: 0x00021401, Data4: [8]byte{0xC0, 0, 0, 0, 0, 0, 0, 0x46}}
	iidShellLinkW  = windows.GUID{Data1: 0x000214F9, Data4: [8]byte{0xC0, 0, 0, 0, 0, 0, 0, 0x46}}
	iidPersistFile = windows.GUID{Data1: 0x0000010B, Data4: [8]byte{0xC0, 0, 0, 0, 0, 0, 0, 0x46}}
)

// shellLink is an IShellLinkW, every method in order, though only four
// setters are called.
type shellLink struct {
	vtable *struct {
		queryInterface, addRef, release              uintptr
		getPath, getIDList, setIDList                uintptr
		getDescription, setDescription               uintptr
		getWorkingDirectory, setWorkingDirectory     uintptr
		getArguments, setArguments                   uintptr
		getHotkey, setHotkey, getShowCmd, setShowCmd uintptr
		getIconLocation, setIconLocation             uintptr
		setRelativePath, resolve, setPath            uintptr
	}
}

// persistFile is the same object's IPersistFile, which saves it.
type persistFile struct {
	vtable *struct {
		queryInterface, addRef, release uintptr
		getClassID, isDirty, load, save uintptr
		saveCompleted, getCurFile       uintptr
	}
}

// StartMenuShortcut is where the helper's Start menu entry lives: this
// user's own Programs folder, which needs no administrator, under the
// name Settings › Apps shows.
func StartMenuShortcut(title string) (string, error) {
	programs, err := windows.KnownFolderPath(windows.FOLDERID_Programs, 0)
	if err != nil {
		return "", err
	}
	return filepath.Join(programs, shortcutName(title)), nil
}

// WriteShortcut makes the shortcut at `lnk`, or replaces it: `target`
// started in `dir`, with its own icon and `description` as the tooltip.
func WriteShortcut(lnk, target, dir, description string) error {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()

	switch err := windows.CoInitializeEx(0, windows.COINIT_APARTMENTTHREADED|windows.COINIT_DISABLE_OLE1DDE); {
	case err == nil, errors.Is(err, sFalse):
		defer windows.CoUninitialize()
	case errors.Is(err, rpcChangedMode):
		// This thread already has COM, set up another way. It still works.
	default:
		return fmt.Errorf("COM could not be started: %w", err)
	}

	var link *shellLink
	hr, _, _ := procCoCreateInstance.Call(
		uintptr(unsafe.Pointer(&clsidShellLink)), 0, clsctxInprocServer,
		uintptr(unsafe.Pointer(&iidShellLinkW)), uintptr(unsafe.Pointer(&link)))
	if int32(hr) < 0 || link == nil {
		return fmt.Errorf("Windows' shortcut maker did not start (0x%08X)", uint32(hr))
	}
	this := uintptr(unsafe.Pointer(link))
	defer syscall.SyscallN(link.vtable.release, this)

	for _, set := range []struct {
		method uintptr
		value  string
		what   string
	}{
		{link.vtable.setPath, target, "program"},
		{link.vtable.setWorkingDirectory, dir, "folder"},
		{link.vtable.setDescription, description, "description"},
	} {
		text, err := windows.UTF16PtrFromString(set.value)
		if err != nil {
			return err
		}
		if hr, _, _ := syscall.SyscallN(set.method, this, uintptr(unsafe.Pointer(text))); int32(hr) < 0 {
			return fmt.Errorf("the shortcut's %s could not be set (0x%08X)", set.what, uint32(hr))
		}
	}
	icon, err := windows.UTF16PtrFromString(target)
	if err != nil {
		return err
	}
	if hr, _, _ := syscall.SyscallN(link.vtable.setIconLocation, this, uintptr(unsafe.Pointer(icon)), 0); int32(hr) < 0 {
		return fmt.Errorf("the shortcut's icon could not be set (0x%08X)", uint32(hr))
	}

	var file *persistFile
	hr, _, _ = syscall.SyscallN(link.vtable.queryInterface, this,
		uintptr(unsafe.Pointer(&iidPersistFile)), uintptr(unsafe.Pointer(&file)))
	if int32(hr) < 0 || file == nil {
		return fmt.Errorf("the shortcut could not be saved (0x%08X)", uint32(hr))
	}
	fileThis := uintptr(unsafe.Pointer(file))
	defer syscall.SyscallN(file.vtable.release, fileThis)
	name, err := windows.UTF16PtrFromString(lnk)
	if err != nil {
		return err
	}
	// fRemember = TRUE: this file is now the object's own.
	if hr, _, _ := syscall.SyscallN(file.vtable.save, fileThis, uintptr(unsafe.Pointer(name)), 1); int32(hr) < 0 {
		return fmt.Errorf("the shortcut could not be saved to %s (0x%08X)", lnk, uint32(hr))
	}
	return nil
}

// RemoveShortcut takes the entry out of the Start menu. One that is not
// there is already removed.
func RemoveShortcut(lnk string) error {
	err := os.Remove(lnk)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	return err
}
