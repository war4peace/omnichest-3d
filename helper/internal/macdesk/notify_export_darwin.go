//go:build darwin

package macdesk

// The one function macOS's notification answers call into Go. It is a
// file of its own because a file that exports to C may only declare
// things in its preamble, and notify_darwin.go defines the Objective-C
// that calls it.

import "C"

//export omnichestNoticeEvent
func omnichestNoticeEvent(kind C.int, identifier, detail *C.char) {
	noticeEvent(int(kind), C.GoString(identifier), C.GoString(detail))
}
