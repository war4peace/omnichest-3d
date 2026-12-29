// Package logfile writes the helper's log, and keeps it small. A program
// with no console window has nowhere else to say what happened, and a
// log nobody prunes is a log that fills a disk.
package logfile

import (
	"os"
	"path/filepath"
	"strconv"
	"sync"
)

// rename is os.Rename, swappable so a test can refuse it the way Windows
// does while another handle holds the file open.
var rename = os.Rename

// Writer is an io.Writer that rotates.
type Writer struct {
	path string
	max  int64
	keep int

	mu   sync.Mutex
	file *os.File
	size int64
}

// Open opens the log, making its folder if needed. `max` is the size one
// file may reach, and `keep` how many older ones to hold on to.
func Open(path string, max int64, keep int) (*Writer, error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, err
	}
	w := &Writer{path: path, max: max, keep: keep}
	if err := w.reopen(false); err != nil {
		return nil, err
	}
	return w, nil
}

func (w *Writer) reopen(truncate bool) error {
	flags := os.O_WRONLY | os.O_CREATE | os.O_APPEND
	if truncate {
		flags |= os.O_TRUNC
	}
	file, err := os.OpenFile(w.path, flags, 0o600)
	if err != nil {
		return err
	}
	info, err := file.Stat()
	if err != nil {
		file.Close()
		return err
	}
	w.file, w.size = file, info.Size()
	return nil
}

// Write adds a line, rotating first if this one would not fit.
func (w *Writer) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.file == nil {
		return len(p), nil
	}
	if w.max > 0 && w.size+int64(len(p)) > w.max {
		w.rotate()
	}
	n, err := w.file.Write(p)
	w.size += int64(n)
	return n, err
}

// rotate moves helper.log to helper.log.1, and so on.
//
// If helper.log itself cannot be moved aside, it is emptied instead, so
// the size ceiling holds whatever else has the file open. On Windows a
// rename fails while any other handle opened without FILE_SHARE_DELETE
// exists - a second helper process, or once the runtime's own duplicate
// for crash output, which is why that goes to a file of its own now
// (OpenCrashFile). The error used to be discarded and the same file
// reopened for appending, so the log grew without limit and every write
// shuffled the older ones. Losing the last megabyte is the lesser harm.
func (w *Writer) rotate() {
	w.file.Close()
	for i := w.keep; i >= 1; i-- {
		older := w.path + "." + strconv.Itoa(i+1)
		newer := w.path + "." + strconv.Itoa(i)
		if i == w.keep {
			_ = os.Remove(newer)
			continue
		}
		_ = rename(newer, older)
	}
	truncate := false
	if w.keep >= 1 {
		truncate = rename(w.path, w.path+".1") != nil
	} else {
		truncate = os.Remove(w.path) != nil
	}
	if err := w.reopen(truncate); err != nil {
		w.file = nil
	}
}

// Close closes the file.
func (w *Writer) Close() error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.file == nil {
		return nil
	}
	err := w.file.Close()
	w.file = nil
	return err
}

// OpenCrashFile opens the file a Go crash is written to, emptying it
// first once it has passed `max` bytes.
//
// Never the rotating log itself: debug.SetCrashOutput duplicates the
// handle it is given and keeps the duplicate for the life of the
// process, and on Windows that duplicate stops the log from ever being
// renamed. A crash file nobody rotates can be held open forever without
// harm, and a crash is rare enough that the ceiling is only ever reached
// by a helper that keeps crashing.
func OpenCrashFile(path string, max int64) (*os.File, error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, err
	}
	flags := os.O_WRONLY | os.O_CREATE | os.O_APPEND
	if info, err := os.Stat(path); err == nil && info.Size() > max {
		flags |= os.O_TRUNC
	}
	return os.OpenFile(path, flags, 0o600)
}
