//go:build darwin

package macdesk

import (
	"errors"
	"fmt"
)

// Installing for this person alone, with no administrator: the app in
// their own Applications folder and, on a first install, a login item
// that starts it at login (login_darwin.go).

// InstallApp copies the app the program at `program` is inside into
// place, over an older one.
func InstallApp(program string) error {
	bundle, ok := BundleOf(program)
	if !ok {
		return fmt.Errorf("%s is not inside an app", program)
	}
	return replaceApp(bundle, InstalledApp())
}

// RemoveInstalled takes away what installing put there: the login item,
// then the app. A program may delete its own files on a Mac while it
// runs, so the copy removing them needs no copy of itself to finish, as
// Windows does. It runs from the installed app (Remove from this
// computer… starts it with --uninstall), which is the app macOS knows as
// the login item.
func RemoveInstalled() error {
	var failed []error
	if err := leaveLogin(); err != nil {
		failed = append(failed, err)
	}
	if err := removeApp(InstalledApp()); err != nil {
		failed = append(failed, err)
	}
	return errors.Join(failed...)
}
