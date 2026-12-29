package winapi

import "strings"

// reusedWindow is, of the Explorer windows open now - front to back, as
// EnumWindows gives them - the one already showing `folder`, or 0.
//
// Explorer shows a folder in the window already showing it: Its folder on
// a second model of one folder, or after Open folder on it, selects the
// file there and leaves that window where it was, behind the browser the
// click was made in. bringForward finds only a NEW window, so this finds
// the one reused, by its title: the folder's name, or its full path when
// "Display the full path in the title bar" is ticked - with " - File
// Explorer" after it on Windows 11. Of two windows on folders of the same
// name, the one nearer the front. Kept free of Windows calls, so `go test`
// on any machine can try it.
func reusedWindow(windows []uintptr, titleOf func(uintptr) string, folder string) uintptr {
	full := strings.TrimRight(folder, `\/`)
	name := full
	if i := strings.LastIndexAny(full, `\/`); i >= 0 {
		name = full[i+1:]
	}
	if name == "" {
		return 0
	}
	for _, hwnd := range windows {
		title := titleOf(hwnd)
		for _, shown := range []string{name, full} {
			if strings.EqualFold(title, shown) || hasPrefixFold(title, shown+" - ") {
				return hwnd
			}
		}
	}
	return 0
}

func hasPrefixFold(s, prefix string) bool {
	return len(s) >= len(prefix) && strings.EqualFold(s[:len(prefix)], prefix)
}
