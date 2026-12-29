package logfile

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestTheLogRotatesAndKeepsWhatWasAsked(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "sub", "helper.log")
	w, err := Open(path, 64, 2)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	for i := 0; i < 20; i++ {
		if _, err := w.Write([]byte(strings.Repeat("x", 20) + "\n")); err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"helper.log", "helper.log.1", "helper.log.2"} {
		if _, err := os.Stat(filepath.Join(dir, "sub", name)); err != nil {
			t.Errorf("%s: %v", name, err)
		}
	}
	if _, err := os.Stat(filepath.Join(dir, "sub", "helper.log.3")); !os.IsNotExist(err) {
		t.Error("only two older logs are kept")
	}
	info, err := os.Stat(path)
	if err != nil || info.Size() > 64 {
		t.Errorf("%v %v", info.Size(), err)
	}
}

func TestWritingCarriesOnAfterClose(t *testing.T) {
	dir := t.TempDir()
	w, err := Open(filepath.Join(dir, "helper.log"), 1024, 1)
	if err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := w.Write([]byte("after close\n")); err != nil {
		t.Fatal("a log line must never be the thing that stops the helper")
	}
}

// On Windows a file cannot be renamed while another handle without
// FILE_SHARE_DELETE is open on it - the runtime's crash-output duplicate
// once, or a second helper process. The error used to be discarded, the
// same file reopened for appending, and the log grew without limit.
func TestTheCeilingHoldsWhenTheLogCannotBeRenamed(t *testing.T) {
	refused := func(oldpath, newpath string) error {
		return &os.LinkError{Op: "rename", Old: oldpath, New: newpath, Err: os.ErrPermission}
	}
	saved := rename
	rename = refused
	defer func() { rename = saved }()

	dir := t.TempDir()
	path := filepath.Join(dir, "helper.log")
	const max = 1024
	w, err := Open(path, max, 2)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	line := []byte(strings.Repeat("x", 99) + "\n")
	for written := 0; written < 50*max; written += len(line) {
		if _, err := w.Write(line); err != nil {
			t.Fatal(err)
		}
	}

	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if info.Size() > max {
		t.Errorf("helper.log is %d bytes against a ceiling of %d", info.Size(), max)
	}
}

func TestTheCrashFileIsEmptiedOnlyOncePastItsCeiling(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "sub", "helper-crash.log")
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("an earlier crash\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	f, err := OpenCrashFile(path, 1024)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = f.WriteString("another\n")
	f.Close()
	if got, _ := os.ReadFile(path); string(got) != "an earlier crash\nanother\n" {
		t.Errorf("under the ceiling it appends; got %q", got)
	}

	if err := os.WriteFile(path, []byte(strings.Repeat("y", 2000)), 0o600); err != nil {
		t.Fatal(err)
	}
	f, err = OpenCrashFile(path, 1024)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = f.WriteString("fresh\n")
	f.Close()
	if got, _ := os.ReadFile(path); string(got) != "fresh\n" {
		t.Errorf("past the ceiling it starts again; got %d bytes", len(got))
	}
}
