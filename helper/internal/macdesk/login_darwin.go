//go:build darwin

package macdesk

/*
#cgo CFLAGS: -x objective-c -fobjc-arc
#cgo LDFLAGS: -framework Foundation -framework ServiceManagement
#import <Foundation/Foundation.h>
#import <ServiceManagement/ServiceManagement.h>
#include <stdlib.h>
#include <string.h>

// The app as a login item (SMAppService's mainAppService, macOS 13):
// the same switch System Settings › General › Login Items shows.
static int omnichestLoginStatus(void) {
	if (@available(macOS 13.0, *)) {
		return (int)[SMAppService mainAppService].status;
	}
	return -1;
}

// NULL when done, or why not, to be freed.
static char *omnichestLoginSet(int on) {
	if (@available(macOS 13.0, *)) {
		NSError *error = nil;
		BOOL ok = on ? [[SMAppService mainAppService] registerAndReturnError:&error]
		             : [[SMAppService mainAppService] unregisterAndReturnError:&error];
		if (ok) {
			return NULL;
		}
		const char *why = error.localizedDescription.UTF8String;
		return strdup(why != NULL ? why : "macOS gave no reason");
	}
	return strdup("this macOS has no login items for apps");
}

static void omnichestOpenLoginItems(void) {
	if (@available(macOS 13.0, *)) {
		[SMAppService openSystemSettingsLoginItems];
	}
}
*/
import "C"

import (
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"unsafe"
)

// Starting at login: the app is a login item of the person's, through
// macOS's own interface for one (SMAppService), so the helper's tick and
// the switch System Settings › General › Login Items shows are one
// switch. A launch agent the helper wrote itself was the first way; with
// it, turning the helper off in Login Items stopped it and left the
// agent's file, so the helper's tick said it would start at login when
// it would not (measured).

// The status macOS gives the app's login item (SMAppServiceStatus).
const (
	loginNotRegistered    = 0
	loginEnabled          = 1
	loginRequiresApproval = 2
	loginNotFound         = 3
)

func loginStatus() int { return int(C.omnichestLoginStatus()) }

func setLogin(on bool) error {
	flag := C.int(0)
	if on {
		flag = 1
	}
	why := C.omnichestLoginSet(flag)
	if why == nil {
		return nil
	}
	defer C.free(unsafe.Pointer(why))
	return errors.New(C.GoString(why))
}

// RunsAtLogin is whether macOS will start the helper when the person
// logs in: its login item is there and switched on.
func (d *Desktop) RunsAtLogin() bool { return loginStatus() == loginEnabled }

// SetRunAtLogin makes the running app a login item, or no longer one.
// `program` is not needed: macOS knows the app that asks. When the person
// turned it off in Login Items, only they can turn it on there, so
// System Settings is opened on it.
func (d *Desktop) SetRunAtLogin(program string, on bool) error {
	if !on {
		if loginStatus() == loginNotRegistered {
			return nil
		}
		return setLogin(false)
	}
	if loginStatus() == loginRequiresApproval {
		C.omnichestOpenLoginItems()
		return errors.New("turn it on in System Settings › General › Login Items")
	}
	if err := setLogin(true); err != nil {
		return err
	}
	if loginStatus() == loginRequiresApproval {
		C.omnichestOpenLoginItems()
		return errors.New("turn it on in System Settings › General › Login Items")
	}
	return nil
}

// loginRequestName is a file the installer leaves in the settings folder
// on a first install: the installer runs from the download, and a login
// item is made by the app that is to start, so the installed copy makes
// it on its first start (TakeLoginRequest).
const loginRequestName = "start-at-login"

// RequestLoginAtFirstStart asks the installed copy to make itself a login
// item when it starts.
func RequestLoginAtFirstStart() error {
	return os.WriteFile(filepath.Join(DataDir(), loginRequestName), nil, 0o600)
}

// TakeLoginRequest makes this app a login item when the installer asked
// for it, once.
func (d *Desktop) TakeLoginRequest() {
	path := filepath.Join(DataDir(), loginRequestName)
	if _, err := os.Stat(path); err != nil {
		return
	}
	_ = os.Remove(path)
	if err := d.SetRunAtLogin("", true); err != nil {
		slog.Warn("could not make the helper start at login", "error", err)
		return
	}
	slog.Info("the helper starts at login", "status", loginStatus())
}

// leaveLogin takes the app off the login items, for its removal.
func leaveLogin() error {
	if loginStatus() == loginNotRegistered || loginStatus() == loginNotFound {
		return nil
	}
	return setLogin(false)
}
