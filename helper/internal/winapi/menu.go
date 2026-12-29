package winapi

import "omnichest3d/helper/internal/desktop"

// The tray's own vocabulary lives in internal/desktop, where the program
// logic reads it. These names keep tray_windows.go reading as it did: they
// are the same types, not copies. tray_windows.go turns them into real menus
// and real icons.

// MenuItem is desktop.MenuItem.
type MenuItem = desktop.MenuItem

// Icon is desktop.Icon.
type Icon = desktop.Icon

const (
	IconNormal       = desktop.IconNormal
	IconAttention    = desktop.IconAttention
	IconBusy         = desktop.IconBusy
	IconPrinting     = desktop.IconPrinting
	IconBusyPrinting = desktop.IconBusyPrinting

	IconWarning             = desktop.IconWarning
	IconBusyWarning         = desktop.IconBusyWarning
	IconPrintingWarning     = desktop.IconPrintingWarning
	IconBusyPrintingWarning = desktop.IconBusyPrintingWarning
)
