//go:build windows

package winapi

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"

	"omnichest3d/helper/internal/library"
	"omnichest3d/helper/internal/slicers"
	"omnichest3d/helper/internal/winpath"
)

// System is this Windows machine: the registry, the filesystem, the
// mapped drives and the programs to start. It is what the packages
// above are given in place of their interfaces.
type System struct{}

// --- the registry --------------------------------------------------------

const (
	uninstallPath = `SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall`
	appPathsPath  = `SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths`
	runPath       = `Software\Microsoft\Windows\CurrentVersion\Run`
	// RunValueName and UninstallKeyName are what the helper calls itself
	// in the registry.
	RunValueName     = "OmniChest 3D Helper"
	UninstallKeyName = "OmniChest3DHelper"
)

type registryPlace struct {
	root   registry.Key
	access uint32
}

// Both views of HKLM matter: a 32-bit installer's entries land in
// WOW6432Node, and CPack's NSIS installers are 32-bit.
var uninstallPlaces = []registryPlace{
	{registry.LOCAL_MACHINE, registry.WOW64_64KEY},
	{registry.LOCAL_MACHINE, registry.WOW64_32KEY},
	{registry.CURRENT_USER, 0},
}

// UninstallEntries reads "Programs and Features".
func (System) UninstallEntries() []slicers.UninstallEntry {
	var out []slicers.UninstallEntry
	for _, place := range uninstallPlaces {
		root, err := registry.OpenKey(place.root, uninstallPath,
			registry.ENUMERATE_SUB_KEYS|registry.QUERY_VALUE|place.access)
		if err != nil {
			continue
		}
		names, err := root.ReadSubKeyNames(-1)
		if err != nil {
			root.Close()
			continue
		}
		for _, name := range names {
			key, err := registry.OpenKey(root, name, registry.QUERY_VALUE|place.access)
			if err != nil {
				continue
			}
			entry := slicers.UninstallEntry{
				Key:             name,
				DisplayName:     stringValue(key, "DisplayName"),
				DisplayVersion:  stringValue(key, "DisplayVersion"),
				Publisher:       stringValue(key, "Publisher"),
				InstallLocation: stringValue(key, "InstallLocation"),
				DisplayIcon:     stringValue(key, "DisplayIcon"),
				UninstallString: stringValue(key, "UninstallString"),
			}
			key.Close()
			if entry.DisplayName != "" {
				out = append(out, entry)
			}
		}
		root.Close()
	}
	return out
}

// SchemeCommand reads what a link scheme runs.
func (System) SchemeCommand(scheme string) string {
	key, err := registry.OpenKey(registry.CLASSES_ROOT, scheme+`\shell\open\command`, registry.QUERY_VALUE)
	if err != nil {
		return ""
	}
	defer key.Close()
	return stringValue(key, "")
}

// AppPath reads the App Paths entry for a program name.
func (System) AppPath(program string) string {
	for _, place := range uninstallPlaces {
		key, err := registry.OpenKey(place.root, appPathsPath+`\`+program, registry.QUERY_VALUE|place.access)
		if err != nil {
			continue
		}
		value := stringValue(key, "")
		key.Close()
		if value != "" {
			return value
		}
	}
	return ""
}

// VendorInstallDir reads an install folder a vendor recorded under
// HKLM\Software.
func (System) VendorInstallDir(vendorKey string) string {
	for _, place := range uninstallPlaces {
		key, err := registry.OpenKey(place.root, `SOFTWARE\`+vendorKey, registry.QUERY_VALUE|place.access)
		if err != nil {
			continue
		}
		value := stringValue(key, "InstallDir")
		if value == "" {
			value = stringValue(key, "")
		}
		key.Close()
		if value != "" {
			return value
		}
	}
	return ""
}

func stringValue(key registry.Key, name string) string {
	value, valueType, err := key.GetStringValue(name)
	if err != nil {
		return ""
	}
	if valueType == registry.EXPAND_SZ {
		if expanded, err := registry.ExpandString(value); err == nil {
			value = expanded
		}
	}
	return strings.TrimSpace(value)
}

// SetRunAtLogin adds or removes the helper's entry in the current
// user's Run key. No administrator rights are needed for HKCU.
func SetRunAtLogin(exe string, on bool) error {
	key, _, err := registry.CreateKey(registry.CURRENT_USER, runPath, registry.SET_VALUE|registry.QUERY_VALUE)
	if err != nil {
		return err
	}
	defer key.Close()
	if !on {
		err := key.DeleteValue(RunValueName)
		if errors.Is(err, registry.ErrNotExist) {
			return nil
		}
		return err
	}
	return key.SetStringValue(RunValueName, `"`+exe+`"`)
}

// RunsAtLogin reports whether the helper starts with Windows, and from
// where.
func RunsAtLogin() (string, bool) {
	key, err := registry.OpenKey(registry.CURRENT_USER, runPath, registry.QUERY_VALUE)
	if err != nil {
		return "", false
	}
	defer key.Close()
	value := stringValue(key, RunValueName)
	return winpath.Unquote(value), value != ""
}

// UninstallEntryValues is what Settings › Apps shows.
type UninstallEntryValues struct {
	DisplayName     string
	DisplayVersion  string
	Publisher       string
	DisplayIcon     string
	InstallLocation string
	UninstallString string
	EstimatedSizeKB uint32
}

// WriteUninstallEntry puts the helper in Settings › Apps, for this user
// only, so it can be removed the way any other program is.
func WriteUninstallEntry(values UninstallEntryValues) error {
	key, _, err := registry.CreateKey(registry.CURRENT_USER, uninstallPath+`\`+UninstallKeyName, registry.SET_VALUE)
	if err != nil {
		return err
	}
	defer key.Close()
	pairs := map[string]string{
		"DisplayName":     values.DisplayName,
		"DisplayVersion":  values.DisplayVersion,
		"Publisher":       values.Publisher,
		"DisplayIcon":     values.DisplayIcon,
		"InstallLocation": values.InstallLocation,
		"UninstallString": values.UninstallString,
	}
	for name, value := range pairs {
		if err := key.SetStringValue(name, value); err != nil {
			return err
		}
	}
	for name, value := range map[string]uint32{"NoModify": 1, "NoRepair": 1, "EstimatedSize": values.EstimatedSizeKB} {
		if err := key.SetDWordValue(name, value); err != nil {
			return err
		}
	}
	return nil
}

// RemoveUninstallEntry takes the helper out of Settings › Apps.
func RemoveUninstallEntry() error {
	err := registry.DeleteKey(registry.CURRENT_USER, uninstallPath+`\`+UninstallKeyName)
	if errors.Is(err, registry.ErrNotExist) {
		return nil
	}
	return err
}

// --- files ---------------------------------------------------------------

// FileExists reports whether a path is there at all.
func (System) FileExists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

// IsRegularFile reports whether the path is a file, as opposed to a
// folder or something stranger.
func (System) IsRegularFile(path string) (bool, error) {
	info, err := os.Stat(path)
	if err != nil {
		return false, err
	}
	return info.Mode().IsRegular(), nil
}

// IsDirectory reports whether the path is a folder.
func (System) IsDirectory(path string) (bool, error) {
	info, err := os.Stat(path)
	if err != nil {
		return false, err
	}
	return info.IsDir(), nil
}

// FullPath resolves a path the way Windows itself would, which is the
// last word on where it points: trailing dots and spaces, short names
// and anything else the checks did not know about are settled here.
func (System) FullPath(path string) (string, error) {
	buffer := make([]uint16, windows.MAX_PATH)
	for {
		n, err := windows.GetFullPathName(utf16(path), uint32(len(buffer)), &buffer[0], nil)
		if err != nil {
			return "", err
		}
		if int(n) < len(buffer) {
			return windows.UTF16ToString(buffer[:n]), nil
		}
		buffer = make([]uint16, n+1)
	}
}

// ANSISafe reports whether this path can be put on a command line
// without a program that reads GetCommandLineA seeing something else.
//
// The conversion is done with best fit ON - no WC_NO_BEST_FIT_CHARS and
// no WC_ERR_INVALID_CHARS - because the point is to see exactly what
// such a program would be handed, not to ask whether a clean conversion
// exists. `winpath.ANSIMatches` is the comparison, in neutral code
// where it is tested.
//
// A conversion that fails outright is treated as safe: the path could
// not have reached an ANSI program's argv in the first place, and
// refusing every model on a machine whose code page cannot hold their
// names would be a far worse answer than the risk it avoids.
// IsProgram is Windows' rule for a slicer's program: an .exe, which
// Windows starts as itself (slicers.Runnable).
func (System) IsProgram(path string) bool { return slicers.Runnable(path) }

// errNoSandbox: a slicer that runs in a sandbox is a Linux desktop's.
var errNoSandbox = errors.New("Windows starts no slicer in a Flatpak or a Snap")

// StartSandboxed is how a Linux desktop starts a Flatpak or a Snap, which
// nothing found on Windows is (opener.Launcher).
func (System) StartSandboxed(slicer slicers.Slicer, args, files []string) error {
	return errNoSandbox
}

func (System) ANSISafe(path string) bool {
	wide := encodeUTF16(path)
	n, _, _ := procWideCharToMultiByte.Call(
		uintptr(cpACP), 0, uintptr(unsafe.Pointer(&wide[0])), uintptr(len(wide)-1), 0, 0, 0, 0,
	)
	if n == 0 {
		return true
	}
	buffer := make([]byte, n)
	written, _, _ := procWideCharToMultiByte.Call(
		uintptr(cpACP), 0, uintptr(unsafe.Pointer(&wide[0])), uintptr(len(wide)-1),
		uintptr(unsafe.Pointer(&buffer[0])), n, 0, 0,
	)
	if written == 0 {
		return true
	}
	return winpath.ANSIMatches(path, string(buffer[:written]))
}

// CanonicalPath is the path as it is spelled on disk. The PrusaSlicer
// family finds its running window by hashing the path it was started
// with, so a differently spelled path opens a second window instead.
func (System) CanonicalPath(path string) string {
	handle, err := windows.CreateFile(utf16(path), windows.FILE_READ_ATTRIBUTES,
		windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE,
		nil, windows.OPEN_EXISTING, windows.FILE_FLAG_BACKUP_SEMANTICS, 0)
	if err != nil {
		return path
	}
	defer windows.CloseHandle(handle)
	buffer := make([]uint16, windows.MAX_PATH)
	n, err := windows.GetFinalPathNameByHandle(handle, &buffer[0], uint32(len(buffer)), fileNameNormalized|volumeNameDOS)
	if err != nil {
		return path
	}
	if int(n) >= len(buffer) {
		buffer = make([]uint16, n+1)
		if n, err = windows.GetFinalPathNameByHandle(handle, &buffer[0], uint32(len(buffer)), fileNameNormalized|volumeNameDOS); err != nil {
			return path
		}
	}
	full := windows.UTF16ToString(buffer[:n])
	// Windows answers in its own long-path spelling; the slicers want
	// the everyday one.
	if rest, ok := strings.CutPrefix(full, `\\?\UNC\`); ok {
		return `\\` + rest
	}
	return strings.TrimPrefix(full, `\\?\`)
}

type vsFixedFileInfo struct {
	Signature        uint32
	StrucVersion     uint32
	FileVersionMS    uint32
	FileVersionLS    uint32
	ProductVersionMS uint32
	ProductVersionLS uint32
	FileFlagsMask    uint32
	FileFlags        uint32
	FileOS           uint32
	FileType         uint32
	FileSubtype      uint32
	FileDateMS       uint32
	FileDateLS       uint32
}

// FileVersion reads a program's own version, for the slicers whose
// installers record none.
func (System) FileVersion(path string) string {
	block, err := versionBlock(path)
	if err != nil {
		return ""
	}
	var info *vsFixedFileInfo
	var size uint32
	if err := windows.VerQueryValue(unsafe.Pointer(&block[0]), `\`, unsafe.Pointer(&info), &size); err != nil || info == nil {
		return ""
	}
	parts := []uint32{info.FileVersionMS >> 16, info.FileVersionMS & 0xFFFF, info.FileVersionLS >> 16, info.FileVersionLS & 0xFFFF}
	for len(parts) > 2 && parts[len(parts)-1] == 0 {
		parts = parts[:len(parts)-1]
	}
	if parts[0] == 0 && parts[1] == 0 {
		return ""
	}
	text := make([]string, 0, len(parts))
	for _, part := range parts {
		text = append(text, fmt.Sprint(part))
	}
	return strings.Join(text, ".")
}

// ProductName reads a program's own name, which is what a custom slicer
// is called by default.
func (System) ProductName(path string) string {
	block, err := versionBlock(path)
	if err != nil {
		return ""
	}
	var translation *struct{ Language, CodePage uint16 }
	var size uint32
	if err := windows.VerQueryValue(unsafe.Pointer(&block[0]), `\VarFileInfo\Translation`, unsafe.Pointer(&translation), &size); err != nil || translation == nil {
		return ""
	}
	query := fmt.Sprintf(`\StringFileInfo\%04x%04x\ProductName`, translation.Language, translation.CodePage)
	var value *uint16
	if err := windows.VerQueryValue(unsafe.Pointer(&block[0]), query, unsafe.Pointer(&value), &size); err != nil || value == nil {
		return ""
	}
	return strings.TrimSpace(windows.UTF16PtrToString(value))
}

func versionBlock(path string) ([]byte, error) {
	size, err := windows.GetFileVersionInfoSize(path, nil)
	if err != nil || size == 0 {
		return nil, errors.New("no version information")
	}
	block := make([]byte, size)
	if err := windows.GetFileVersionInfo(path, 0, size, unsafe.Pointer(&block[0])); err != nil {
		return nil, err
	}
	return block, nil
}

// --- starting a program --------------------------------------------------

// Launch starts a slicer. os/exec quotes each argument and calls
// CreateProcessW: there is no shell anywhere, so nothing in a file name
// can be read as a command.
func (System) Launch(program string, args []string, dir string) error {
	cmd := exec.Command(program, args...)
	cmd.Dir = dir
	cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: windows.CREATE_NEW_PROCESS_GROUP}
	// So the slicer's window comes to the front instead of flashing on the
	// taskbar.
	note := allowForeground()
	if err := cmd.Start(); err != nil {
		return err
	}
	slog.Info("started a slicer", "program", program, "foreground", note)
	// The helper does not wait for a slicer: it may stay open for hours.
	return cmd.Process.Release()
}

// --- drives --------------------------------------------------------------

// Drives lists the network drives this logon session has mapped. Only
// this session's, which is why the helper must not run as an
// administrator or as a service: those see different drives, or none.
func (System) Drives() []library.Drive {
	buffer := make([]uint16, 512)
	n, err := windows.GetLogicalDriveStrings(uint32(len(buffer)), &buffer[0])
	if err != nil {
		return nil
	}
	if int(n) > len(buffer) {
		buffer = make([]uint16, n+1)
		if n, err = windows.GetLogicalDriveStrings(uint32(len(buffer)), &buffer[0]); err != nil {
			return nil
		}
	}
	var out []library.Drive
	for _, root := range splitUTF16List(buffer[:n]) {
		if windows.GetDriveType(utf16(root)) != windows.DRIVE_REMOTE {
			continue
		}
		letter := strings.TrimRight(root, `\`)
		out = append(out, library.Drive{Letter: letter, UNC: remoteName(letter)})
	}
	return out
}

// remoteName asks what a drive letter is mapped to. A drive that is
// mapped but not connected still answers with its remote name.
func remoteName(letter string) string {
	length := uint32(windows.MAX_PATH)
	for attempt := 0; attempt < 2; attempt++ {
		buffer := make([]uint16, length)
		result, _, _ := procWNetGetConnection.Call(
			uintptr(unsafe.Pointer(utf16(letter))),
			uintptr(unsafe.Pointer(&buffer[0])),
			uintptr(unsafe.Pointer(&length)),
		)
		switch result {
		case 0, uintptr(windows.ERROR_CONNECTION_UNAVAIL):
			return windows.UTF16ToString(buffer)
		case uintptr(windows.ERROR_MORE_DATA):
			continue
		default:
			return ""
		}
	}
	return ""
}

// Exists reports whether a file or a folder is there, and gives up when
// the context does: a share that is mapped but unreachable answers nothing
// at all, sometimes for half a minute.
func (System) Exists(ctx context.Context, path string) bool {
	answer := make(chan bool, 1)
	go func() {
		_, err := os.Stat(path)
		answer <- err == nil
	}()
	select {
	case ok := <-answer:
		return ok
	case <-ctx.Done():
		return false
	}
}

// --- the shell -----------------------------------------------------------

// OpenURL opens a page in the user's browser. Only http and https
// (winapi.OpenableURL, which is where that rule is tested).
//
// Two kinds of URL reach it. Most are built by the helper from the
// server address the user typed in (the WebUI, Computers). A printer's
// line in the menu opens the address the SERVER sent for it, which is
// checked by printers.WebPage first: scheme, host, and no path, query
// or fragment - a plain GET to /printer/emergency_stop stops a printer,
// so a click must never be able to become one.
func OpenURL(raw string) error {
	if !OpenableURL(raw) {
		return fmt.Errorf("refusing to open %q", raw)
	}
	return windows.ShellExecute(0, utf16("open"), utf16(raw), nil, nil, swShow)
}

// OpenFolder shows a folder in Explorer: the helper's own log folder,
// and a pack's folder when the server asks (the Open folder button). It
// asks Windows to EXPLORE the path, and that verb belongs to folders, so
// a path that turns out to be a file - even one put there after the
// check below - is refused rather than opened or run, which is what
// "open" would do with it.
//
// ShellExecute may hand the work to shell extensions over COM, so the
// goroutine is pinned to its thread and COM is set up around the call,
// single-threaded as the shell expects - the way Activate does it for
// the Store's activation service.
func OpenFolder(path string) error {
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

	info, err := os.Stat(path)
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return fmt.Errorf("%s is not a folder", path)
	}
	// Explorer's new window would only flash on the taskbar: earn the
	// right to bring it forward, and once it is drawn, bring it forward -
	// off this thread, so neither a request nor the tray waits the two
	// seconds that can take.
	front := bringsToFront()
	var before []uintptr
	if front {
		before = explorerWindows()
	}
	note := allowForeground()
	if err := windows.ShellExecute(0, utf16("explore"), utf16(path), nil, nil, swShow); err != nil {
		return err
	}
	go func() {
		window := "left where Windows put it"
		if front {
			window = bringForward(before, path)
		}
		slog.Info("opened a folder", "path", path, "foreground", note, "window", window)
	}()
	return nil
}

// OpenFolder is the opener's way to the same (opener.Launcher).
func (System) OpenFolder(path string) error {
	return OpenFolder(path)
}

// ShowFile shows a file's folder in Explorer with the file selected: a
// model's Its folder. SHOpenFolderAndSelectItems only ever selects, so
// nothing is opened or run, and a folder that took the file's place after
// the check below would be selected in its own parent, no more. A window
// already showing that folder is used again, as Explorer does it, and
// brought forward by its folder's name; a new one is brought forward as
// OpenFolder's is.
func ShowFile(path string) error {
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

	info, err := os.Stat(path)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		return fmt.Errorf("%s is not a file", path)
	}
	wide, err := windows.UTF16PtrFromString(path)
	if err != nil {
		return err
	}
	item, _, callErr := procILCreateFromPath.Call(uintptr(unsafe.Pointer(wide)))
	if item == 0 {
		return fmt.Errorf("Windows could not find %s (%v)", path, callErr)
	}
	defer procCoTaskMemFree.Call(item)

	front := bringsToFront()
	var before []uintptr
	if front {
		before = explorerWindows()
	}
	note := allowForeground()
	// With no child items the one item is the file itself: its parent
	// folder is shown, and the file selected in it.
	// An HRESULT: 32 bits, zero when it worked.
	if hr, _, _ := procSHOpenFolderAndSelectItems.Call(item, 0, 0, 0); uint32(hr) != 0 {
		return fmt.Errorf("Explorer did not show it: %w", windows.Errno(uint32(hr)))
	}
	go func() {
		window := "left where Windows put it"
		if front {
			window = bringForward(before, filepath.Dir(path))
		}
		slog.Info("showed a file in its folder", "path", path, "foreground", note, "window", window)
	}()
	return nil
}

// ShowFile is the opener's way to the same (opener.Launcher).
func (System) ShowFile(path string) error {
	return ShowFile(path)
}

// OpenDocument opens a document in the user's default program for it, as a
// double-click in Explorer does. Opening a file this way runs a file that is
// a program, so it is asked only for the endings the opener allows
// (opener.documentEndings). Where no program is set for the ending, as for
// .md on a new Windows, Windows asks the user which one to use.
func OpenDocument(path string) error {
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

	info, err := os.Stat(path)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		return fmt.Errorf("%s is not a file", path)
	}
	note := allowForeground()
	// No verb: Windows takes the program's own default, as Explorer does.
	err = windows.ShellExecute(0, nil, utf16(path), nil, nil, swShow)
	if errors.Is(err, windows.ERROR_NO_ASSOCIATION) {
		note += ", no default program: Windows asks"
		err = windows.ShellExecute(0, utf16("openas"), utf16(path), nil, nil, swShow)
	}
	if err != nil {
		return err
	}
	slog.Info("opened a document", "path", path, "foreground", note)
	return nil
}

// OpenDocument is the opener's way to the same (opener.Launcher).
func (System) OpenDocument(path string) error {
	return OpenDocument(path)
}
