//go:build unix

package macdesk

import (
	"bufio"
	"errors"
	"log/slog"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
)

// One copy at a time. Holding an exclusive lock on helper.lock in the
// settings folder is being the running helper: the system lets go of it
// when the process ends, however it ends, so a crash leaves nothing
// stale. A newer copy asks the running one to quit through helper.sock
// beside it, in a folder only this user can open. Written for any Unix,
// so this server's tests run it; only the Mac build uses it.

// socketLimit is the longest path a Unix socket may have on a Mac
// (sun_path, 104 bytes with its end).
const socketLimit = 103

// quitWord is what a newer copy sends.
const quitWord = "quit"

// Single is the claim that this is the one running helper.
type Single struct {
	file *os.File
}

func lockPath(dir string) string { return filepath.Join(dir, lockName) }

// socketPath is the socket's place: in the settings folder, or in the
// system's own folder for this user when that path would be too long.
func socketPath(dir string) string {
	path := filepath.Join(dir, socketName)
	if len(path) > socketLimit {
		path = filepath.Join(os.TempDir(), "omnichest3d-helper.sock")
	}
	return path
}

// claim takes the lock in `dir`. `taken` is true when another copy holds
// it.
func claim(dir string) (*Single, bool, error) {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, false, err
	}
	file, err := os.OpenFile(lockPath(dir), os.O_RDWR|os.O_CREATE, 0o600)
	if err != nil {
		return nil, false, err
	}
	if err := syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		file.Close()
		if errors.Is(err, syscall.EWOULDBLOCK) {
			return nil, true, nil
		}
		return nil, false, err
	}
	return &Single{file: file}, false, nil
}

// ClaimSingleInstance takes the lock in the settings folder.
func ClaimSingleInstance() (*Single, bool, error) { return claim(DataDir()) }

// Release lets go of the lock, so an installed copy started next can
// take it.
func (s *Single) Release() {
	if s != nil && s.file != nil {
		_ = syscall.Flock(int(s.file.Fd()), syscall.LOCK_UN)
		_ = s.file.Close()
		s.file = nil
	}
}

// running is whether a copy holds the lock in `dir`.
func running(dir string) bool {
	s, taken, err := claim(dir)
	if err != nil {
		return false
	}
	s.Release()
	return taken
}

// listen answers a newer copy's request on the socket in `dir` by
// calling `quit`. The function it returns stops listening and removes
// the socket.
func listen(dir string, quit func()) (func(), error) {
	path := socketPath(dir)
	// Only the copy holding the lock listens, so a socket already there
	// is one a copy that ended left behind.
	_ = os.Remove(path)
	listener, err := net.Listen("unix", path)
	if err != nil {
		return func() {}, err
	}
	_ = os.Chmod(path, 0o600)
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			go func() {
				defer conn.Close()
				_ = conn.SetReadDeadline(time.Now().Add(5 * time.Second))
				line, _ := bufio.NewReader(conn).ReadString('\n')
				if strings.TrimSpace(line) == quitWord {
					slog.Info("a newer copy asked the helper to quit")
					go quit()
				}
			}()
		}
	}()
	var once sync.Once
	return func() {
		once.Do(func() {
			_ = listener.Close()
			_ = os.Remove(path)
		})
	}, nil
}

// ListenForQuit answers a newer copy's request to stop, which is how an
// update or a removal replaces the running helper.
func ListenForQuit(quit func()) (func(), error) { return listen(DataDir(), quit) }

// askToQuit asks the copy listening in `dir` to stop, and reports whether
// one was there to ask.
func askToQuit(dir string) bool {
	if !running(dir) {
		return false
	}
	conn, err := net.DialTimeout("unix", socketPath(dir), 2*time.Second)
	if err != nil {
		return false
	}
	defer conn.Close()
	_ = conn.SetWriteDeadline(time.Now().Add(2 * time.Second))
	_, err = conn.Write([]byte(quitWord + "\n"))
	return err == nil
}

// AskRunningToQuit asks the running copy to stop, and reports whether one
// was there to ask.
func AskRunningToQuit() bool { return askToQuit(DataDir()) }

// waitForExit waits until no copy holds the lock in `dir`, at most
// `timeout`, and says whether none does.
func waitForExit(dir string, timeout time.Duration) bool {
	deadline := time.Now().Add(timeout)
	for running(dir) {
		if time.Now().After(deadline) {
			return false
		}
		time.Sleep(200 * time.Millisecond)
	}
	return true
}

// WaitForExit waits for the running copy to stop.
func WaitForExit(timeout time.Duration) bool { return waitForExit(DataDir(), timeout) }
