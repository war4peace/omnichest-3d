//go:build darwin

package macdesk

/*
#cgo LDFLAGS: -framework NetFS -framework CoreFoundation
#include <CoreFoundation/CoreFoundation.h>
#include <NetFS/NetFS.h>
#include <errno.h>
#include <stdlib.h>
#include <string.h>

// Mounts the share at `address` as `user` (or as the address says, when
// it is empty) through NetFS, as Finder does: the password from the
// person's keychain, and where it has none macOS's own sign-in when
// `ask`, an authentication error when not. The folder it opened at goes
// into `point`. NetFS's answer: 0 once it is open.
static int omnichestMount(const char *address, const char *user, int ask, char *point, int size) {
	point[0] = 0;
	CFURLRef url = CFURLCreateWithBytes(NULL, (const UInt8 *)address, (CFIndex)strlen(address), kCFStringEncodingUTF8, NULL);
	if (url == NULL) {
		return EINVAL;
	}
	CFStringRef name = NULL;
	if (user != NULL && user[0] != 0) {
		name = CFStringCreateWithCString(NULL, user, kCFStringEncodingUTF8);
	}
	CFMutableDictionaryRef open = CFDictionaryCreateMutable(NULL, 0, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
	CFDictionarySetValue(open, kNAUIOptionKey, ask ? kNAUIOptionAllowUI : kNAUIOptionNoUI);
	CFURLRef in = CFURLCreateWithFileSystemPath(NULL, CFSTR("/Volumes"), kCFURLPOSIXPathStyle, true);
	CFArrayRef mounts = NULL;
	int err = NetFSMountURLSync(url, in, name, NULL, open, NULL, &mounts);
	if (err == 0 && mounts != NULL && CFArrayGetCount(mounts) > 0) {
		CFStringRef first = (CFStringRef)CFArrayGetValueAtIndex(mounts, 0);
		if (!CFStringGetFileSystemRepresentation(first, point, size)) {
			point[0] = 0;
		}
	}
	if (mounts != NULL) {
		CFRelease(mounts);
	}
	CFRelease(open);
	CFRelease(in);
	if (name != NULL) {
		CFRelease(name);
	}
	CFRelease(url);
	return err;
}
*/
import "C"

import (
	"fmt"
	"syscall"
	"unsafe"
)

// netfsMount opens the share at `address` as `user` (shareURL) the way
// Finder's Connect to Server does, not as `open smb://…` does: measured
// on the test Mac, it opened from the keychain with no question, also
// with no share of the server open, where `open` brought Finder's
// sign-in up for a Connect; and the share was not marked as downloaded,
// which `open`'s was (marked.go). With `ask` it waits for the person
// where macOS asks for a password; without, a share the keychain has no
// password for is refused at once, EAUTH, with nothing on the screen
// (measured the same way). It gives the folder it opened at. NetFS is
// told to open it in /Volumes, where it opens a share anyway: left to
// choose, it refused with EINVAL a share another account had open at
// /Volumes/Software, and told, it opened this account's own at
// /Volumes/Software-1 (measured on the test Mac).
func netfsMount(address, user string, ask bool) (string, error) {
	cAddress := C.CString(address)
	defer C.free(unsafe.Pointer(cAddress))
	cUser := C.CString(user)
	defer C.free(unsafe.Pointer(cUser))
	const room = 1024
	point := (*C.char)(C.malloc(room))
	defer C.free(unsafe.Pointer(point))
	cAsk := C.int(0)
	if ask {
		cAsk = 1
	}
	if code := int(C.omnichestMount(cAddress, cUser, cAsk, point, room)); code != 0 {
		if code > 0 && code < 256 {
			return "", syscall.Errno(code)
		}
		return "", fmt.Errorf("NetFS answered %d", code)
	}
	return C.GoString(point), nil
}
