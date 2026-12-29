package macdesk

import (
	"fmt"
	"path/filepath"
)

// Marked apps and marked shares. macOS marks what a browser downloads, an
// app among it, as downloaded, and keeps the mark once the app is let
// run. It marks a share opened by its address - `open smb://…`, a login
// item, a link - the same way, every file on it with it. Measured on the
// test Mac: an app downloaded in a browser that is already running is
// handed no file from such a share - it comes to the front with nothing
// opened, and says nothing - where one installed without a browser takes
// it, and so does the marked app once its mark is taken off. Started
// anew, the marked app opens the file. So the helper never opens a share
// that way itself (OpenShare), and says so, rather than hand a file over
// to nothing, when somebody else did.

// markedShareProblem is why the files cannot be handed to the app called
// `name`, in the words the person reads after "the slicer did not
// start", or "" when they can: the app is marked and running
// (`appMarked`, `appRunning`), and a file is on a marked share.
func markedShareProblem(name string, files []string, mounts []mount, appMarked, appRunning bool) string {
	if !appMarked || !appRunning {
		return ""
	}
	for _, file := range files {
		var holder mount
		for _, m := range mounts {
			if within(filepath.Clean(file), filepath.Clean(m.Point)) && len(m.Point) > len(holder.Point) {
				holder = m
			}
		}
		if holder.Marked {
			return fmt.Sprintf("%s is open already, and macOS hands it no file from %s, as that share was opened. "+
				"Quit %s, then open the model again.", name, filepath.Base(holder.Point), name)
		}
	}
	return ""
}
