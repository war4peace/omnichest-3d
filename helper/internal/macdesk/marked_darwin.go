//go:build darwin

package macdesk

/*
#include <libproc.h>
#include <stdlib.h>
#include <string.h>

// Whether any process's program is inside `prefix`, an app's
// Contents/MacOS/: 1 or 0.
static int omnichestRunning(const char *prefix) {
	int count = proc_listallpids(NULL, 0);
	if (count <= 0) {
		return 0;
	}
	int room = count + 64;
	pid_t *pids = calloc((size_t)room, sizeof(pid_t));
	if (pids == NULL) {
		return 0;
	}
	int n = proc_listallpids(pids, room * (int)sizeof(pid_t));
	size_t length = strlen(prefix);
	char path[PROC_PIDPATHINFO_MAXSIZE];
	int found = 0;
	for (int i = 0; i < n && !found; i++) {
		if (proc_pidpath(pids[i], path, sizeof path) > 0 && strncmp(path, prefix, length) == 0) {
			found = 1;
		}
	}
	free(pids);
	return found;
}
*/
import "C"

import (
	"os"
	"path/filepath"
	"unsafe"

	"golang.org/x/sys/unix"
)

// quarantineName is the extended attribute macOS marks a download with.
const quarantineName = "com.apple.quarantine"

// appMarked is whether the app at `app` carries the mark of a download
// (marked.go): an app downloaded in a browser does; one installed by a
// program that does not mark, or from the App Store, does not.
func appMarked(app string) bool {
	_, err := unix.Getxattr(app, quarantineName, nil)
	return err == nil
}

// appRunning is whether the app at `app` is running: any process whose
// program is in its Contents/MacOS.
func appRunning(app string) bool {
	prefix := C.CString(filepath.Join(app, "Contents", "MacOS") + "/")
	defer C.free(unsafe.Pointer(prefix))
	return C.omnichestRunning(prefix) == 1
}

// cannotHandOver is why `files` cannot be handed to the app at `app`,
// called `name`, or "", asked of this Mac: a share another account holds
// (heldElsewhere), or a marked share (markedShareProblem).
func cannotHandOver(name, app string, files []string) string {
	all, err := allMounts()
	if err != nil {
		return ""
	}
	uid := uint32(os.Getuid())
	if why := heldElsewhere(files, all, uid); why != "" {
		return why
	}
	if !appMarked(app) || !appRunning(app) {
		return ""
	}
	return markedShareProblem(name, files, ours(all, uid), true, true)
}
