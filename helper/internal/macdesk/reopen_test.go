package macdesk

import (
	"errors"
	"fmt"
	"slices"
	"syscall"
	"testing"
	"time"
)

// TestOnlyTheLibrariesClosedSharesAreOpenedAgain: after a restart the
// book says which share each library's folder was on; a share is opened
// once however many libraries are on it, never while it is open, and
// never one the book has seen that no library is on.
func TestOnlyTheLibrariesClosedSharesAreOpenedAgain(t *testing.T) {
	book := shareBook{
		"/Volumes/Software": "//editor@tower.home/Software",
		"/Volumes/stl_lib":  "//editor@tower.home/stl_lib",
		"/Volumes/Backups":  "//editor@tower.home/Backups",
		"/Volumes/Prints":   "//editor@tower.home/Prints",
	}
	mounts := []mount{
		{Point: "/", FSType: "apfs", Source: "/dev/disk3s1s1"},
		{Point: "/Volumes/Prints", FSType: "smbfs", Source: "//editor@tower.home/Prints"},
	}
	folders := []string{
		"/Volumes/Software/3DPrinting/Models",
		"/Volumes/stl_lib",
		"/Volumes/Software/Curated",
		"/Volumes/Prints/Library", // open already
		"/Users/someone/Models",   // this Mac's own disk
		"/Volumes/Gone/Somewhere", // a share never seen open
		"",                        // no folder at all
	}
	got := sharesToReopen(mounts, book, folders)
	want := []string{"smb://tower.home/Software", "smb://tower.home/stl_lib"}
	if !slices.Equal(got, want) {
		t.Errorf("%q, want %q", got, want)
	}
	if got := sharesToReopen(mounts, book, nil); len(got) != 0 {
		t.Errorf("with no library: %q", got)
	}
}

// TestAShareIsTriedAgainOnlyWhileTheNetworkMayComeUp: what macOS gave on
// the test Mac - a server not found, one not answering - is tried again,
// after each wait in turn; a password the keychain has not is not.
func TestAShareIsTriedAgainOnlyWhileTheNetworkMayComeUp(t *testing.T) {
	notFound := fmt.Errorf("macOS did not open smb://tower.home/Software: %w", syscall.EHOSTUNREACH)
	waits := []time.Duration{time.Second, 2 * time.Second, 3 * time.Second}
	run := func(answers ...error) (int, error, []time.Duration) {
		var slept []time.Duration
		i := 0
		tries, err := keepTrying(func() error {
			err := answers[min(i, len(answers)-1)]
			i++
			return err
		}, waits, func(d time.Duration) { slept = append(slept, d) })
		return tries, err, slept
	}

	tries, err, slept := run(notFound, syscall.ETIMEDOUT, nil)
	if tries != 3 || err != nil || !slices.Equal(slept, waits[:2]) {
		t.Errorf("came up at the third try: %d tries, %v, slept %v", tries, err, slept)
	}
	tries, err, slept = run(notFound)
	if tries != 4 || !errors.Is(err, syscall.EHOSTUNREACH) || !slices.Equal(slept, waits) {
		t.Errorf("never came up: %d tries, %v, slept %v", tries, err, slept)
	}
	for _, final := range []error{
		// EAUTH, a Mac's 80, which the Linux this is also tested on has not.
		fmt.Errorf("macOS did not open smb://tower.home/Software: %w", syscall.Errno(80)),
		errors.New("NetFS answered -6003"),
		errors.New("smb://tower.home/Software opened at /Volumes/Software-1, which the mount table does not list"),
	} {
		if tries, _, slept := run(final); tries != 1 || len(slept) != 0 {
			t.Errorf("%v: %d tries", final, tries)
		}
	}
	if tries, err, _ := run(nil); tries != 1 || err != nil {
		t.Errorf("open at once: %d tries, %v", tries, err)
	}
	var total time.Duration
	for _, wait := range reopenWaits {
		total += wait
	}
	if total < 4*time.Minute || total > 6*time.Minute {
		t.Errorf("tried for %v, not about five minutes", total)
	}
}
