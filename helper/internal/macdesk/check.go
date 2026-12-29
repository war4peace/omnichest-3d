package macdesk

import (
	"context"
	"path/filepath"
	"time"

	"omnichest3d/helper/internal/library"
)

// probeTimeout is what one folder may cost, as on Windows and Linux: a
// share that is mounted but unreachable answers nothing at all.
const probeTimeout = 4 * time.Second

func probe(ctx context.Context, path string) bool {
	probeCtx, cancel := context.WithTimeout(ctx, probeTimeout)
	defer cancel()
	return files{}.Exists(probeCtx, path)
}

// under joins a server's path segments to a folder, or says it would not
// stay under it: an empty segment, `.`, `..`, a slash or a NUL in one.
func under(folder string, segments []string) (string, bool) {
	for _, segment := range segments {
		if (paths{}).CheckSegment(segment) != nil {
			return "", false
		}
	}
	return paths{}.Join(folder, segments...), true
}

// checkFolder counts how many of the server's sample folders are under
// `folder`, asking only whether each is there: listing or opening on a
// share would bring macOS's network-volume question up, and checking
// never does.
func checkFolder(ctx context.Context, folder string, samples [][]string) library.Match {
	match := library.Match{Path: filepath.Clean(folder), Of: len(samples)}
	for _, sample := range samples {
		if ctx.Err() != nil {
			break
		}
		if path, ok := under(match.Path, sample); ok && probe(ctx, path) {
			match.Found++
		}
	}
	return match
}
