//go:build darwin

package macdesk

/*
#cgo LDFLAGS: -framework CoreFoundation
#include <CoreFoundation/CoreFoundation.h>

// The file system's spelling of the UTF-8 text `in` (`n` bytes), written
// into `out` (`size` bytes) with a NUL after it; 0 when it has none.
static int omnichestSpell(const char *in, long n, char *out, long size) {
	CFStringRef text = CFStringCreateWithBytes(NULL, (const UInt8 *)in, n, kCFStringEncodingUTF8, false);
	if (text == NULL) {
		return 0;
	}
	Boolean ok = CFStringGetFileSystemRepresentation(text, out, size);
	CFRelease(text);
	return ok ? 1 : 0;
}
*/
import "C"

import (
	"unicode/utf8"
	"unsafe"
)

// spell is one character as macOS writes it in a file's name
// (CFStringGetFileSystemRepresentation), which is how its SMB client
// lists it: ç as c and a cedilla mark, Ω (the ohm sign) as it is.
func spell(r rune) string {
	var in [utf8.UTFMax]byte
	n := utf8.EncodeRune(in[:], r)
	// One character comes apart into four at most, each four bytes at
	// most in UTF-8.
	var out [64]C.char
	if C.omnichestSpell((*C.char)(unsafe.Pointer(&in[0])), C.long(n), &out[0], C.long(len(out))) == 0 {
		return string(in[:n])
	}
	return C.GoString(&out[0])
}
