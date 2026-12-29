package macdesk

import (
	"errors"
	"slices"
	"syscall"
	"time"

	netshare "omnichest3d/helper/internal/share"
)

// Opening the libraries' shares again when the helper starts: a Mac
// closes every share at a restart, where Windows reconnects a mapped
// drive at sign-in. macOS's own way, a share among the Login Items, opens
// it by its address, marked as downloaded (marked.go), and a slicer
// downloaded in a browser and already running is handed nothing from it.
// So the helper opens them itself, as *Open the share* does, unmarked;
// but asks nothing: a share the keychain has no password for, or a server
// that does not answer, is left closed, and *Open the share* is offered
// when a model is opened, as before. Only the shares the libraries'
// folders are on, never another the book has seen.

// sharesToReopen are the shares `folders` - the libraries' folders - are
// on and that are not open in `mounts`, each once, by the address
// shareOf gives from the book.
func sharesToReopen(mounts []mount, book shareBook, folders []string) []string {
	var addresses []string
	var seen []netshare.Address
	for _, folder := range folders {
		address, _ := shareOf(mounts, book, folder)
		a, ok := netshare.Parse(address)
		if !ok || mountOf(mounts, a) != "" || slices.ContainsFunc(seen, a.Is) {
			continue
		}
		seen = append(seen, a)
		addresses = append(addresses, address)
	}
	return addresses
}

// reopenWaits are the waits between tries at a share that did not open
// for a reason worthRetrying, about five minutes in all: at login the
// network can come up after the helper has started.
var reopenWaits = []time.Duration{
	5 * time.Second, 10 * time.Second, 20 * time.Second, 40 * time.Second, 80 * time.Second, 160 * time.Second,
}

// worthRetrying is whether a share that did not open may open at a later
// try: the network not up yet, the server not found or not answering.
// Measured on the test Mac: a server name not found was EHOSTUNREACH at
// once, an address nothing answers at ETIMEDOUT after a minute. A
// password the keychain has not (EAUTH, at once), or any other reason,
// would be the same the next time.
func worthRetrying(err error) bool {
	var errno syscall.Errno
	if !errors.As(err, &errno) {
		return false
	}
	switch errno {
	case syscall.EHOSTUNREACH, syscall.ENETUNREACH, syscall.ENETDOWN, syscall.EHOSTDOWN,
		syscall.ETIMEDOUT, syscall.ECONNREFUSED, syscall.ECONNRESET:
		return true
	}
	return false
}

// keepTrying tries `open`, and again after each of `waits` while it fails
// for a reason worthRetrying; how many tries it took, and the last error.
func keepTrying(open func() error, waits []time.Duration, sleep func(time.Duration)) (int, error) {
	for tries := 1; ; tries++ {
		err := open()
		if err == nil || !worthRetrying(err) || tries > len(waits) {
			return tries, err
		}
		sleep(waits[tries-1])
	}
}
