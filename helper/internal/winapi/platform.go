package winapi

import "omnichest3d/helper/internal/desktop"

// Windows is what the helper says and offers on Windows that it says
// differently elsewhere (desktop.Platform). Every word is the one the helper
// used before the program logic was split from Windows, and platform_test.go
// holds them to it. No Windows calls here, so it is tested on the Linux
// server.
var Windows = desktop.Platform{
	Name:            "windows",
	UnnamedComputer: "Windows PC",
	TrayPlace:       "by the clock",
	FolderExample:   `V:\3DPrinting\Models or \\tower\stl_lib`,
	NotAProgram:     "is not a program (.exe)",
	FileManager:     "Explorer",
	StartAtLogin:    "Start with Windows",
	BringToFront:    true,
	RemoveInMenu:    false,
}

// programPatterns are what Add a slicer's picker offers: a slicer is an
// .exe (slicers.Runnable).
var programPatterns = []string{"*.exe"}
