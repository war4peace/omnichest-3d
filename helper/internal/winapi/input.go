package winapi

// What is decided about bringing a window forward, kept free of Windows
// so it is tested on the server that builds the helper
// (foreground_windows.go does the calling).

// mouseInput is Win32's INPUT holding a MOUSEINPUT, as it lies in memory
// on amd64 - the only architecture the helper is built for. The union
// holds a ULONG_PTR, so it starts at offset 8, not 4, and the whole is
// 40 bytes. SendInput is told that size and refuses any other, so
// input_test.go pins it.
type mouseInput struct {
	Type      uint32
	_         uint32
	Dx        int32
	Dy        int32
	MouseData uint32
	Flags     uint32
	Time      uint32
	ExtraInfo uintptr
}

// newWindow is the first window in `after` that was not open before, or
// 0 when there is none.
func newWindow(before map[uintptr]bool, after []uintptr) uintptr {
	for _, hwnd := range after {
		if hwnd != 0 && !before[hwnd] {
			return hwnd
		}
	}
	return 0
}
