//go:build darwin

package macdesk

import "log/slog"

// StartUpdate unpacks the update the helper fetched and checked
// (protocol.FetchHelper) into the settings folder, and starts the app in it as
// a copy of its own, with --update: it then asks this copy to quit, installs
// itself over it and starts the installed copy, as a download opened from
// Finder does, without asking again. Unpacked by the helper, it carries no
// download mark, so macOS asks nothing either.
func (d *Desktop) StartUpdate(archive string) error {
	app, err := unpackApp(archive, UpdateDir())
	if err != nil {
		_ = ForgetFetchedUpdate()
		return err
	}
	if err := start(openProgram, []string{"-n", app, "--args", "--update"}, ""); err != nil {
		_ = ForgetFetchedUpdate()
		return err
	}
	slog.Info("started the fetched update", "app", app)
	return nil
}
