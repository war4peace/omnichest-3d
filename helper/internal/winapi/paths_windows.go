//go:build windows

package winapi

import (
	"os"
	"path/filepath"

	"golang.org/x/sys/windows"
)

// The folder names the helper uses, under the user's own AppData. Local
// rather than roaming, deliberately: the key and the library folder
// belong to this computer, and would be wrong on another.
const (
	appFolder     = "OmniChest 3D Helper"
	programName   = "OmniChest3D-Helper.exe"
	programsUnder = "Programs"
)

// ProgramName is the helper's own file name.
func ProgramName() string { return programName }

// LocalAppData is %LOCALAPPDATA%, asked of Windows rather than read from
// the environment, which a shortcut or a service can leave wrong.
func LocalAppData() string {
	path, err := windows.KnownFolderPath(windows.FOLDERID_LocalAppData, 0)
	if err != nil {
		return os.Getenv("LOCALAPPDATA")
	}
	return path
}

// DataDir is where settings, the sealed key and the log live.
func DataDir() string {
	return filepath.Join(LocalAppData(), appFolder)
}

// InstallDir is where the helper installs itself for this user.
func InstallDir() string {
	return filepath.Join(LocalAppData(), programsUnder, appFolder)
}

// InstalledProgram is the installed copy's full path.
func InstalledProgram() string {
	return filepath.Join(InstallDir(), programName)
}
