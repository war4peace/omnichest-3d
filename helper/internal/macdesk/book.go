package macdesk

import (
	"encoding/json"
	"os"
	"path/filepath"
)

// The book of shares seen open (share.go) is kept in the helper's
// settings folder, beside the settings store's own files: shares.json, a
// folder and a mount's source a line. Removing the helper removes the
// folder, and the book with it.

// bookName is the book's file in the settings folder.
const bookName = "shares.json"

// loadBook reads the book at `path`; an empty one when there is none,
// or when it cannot be read, since it only remembers what will be seen
// again.
func loadBook(path string) shareBook {
	book := shareBook{}
	data, err := os.ReadFile(path)
	if err != nil {
		return book
	}
	var read map[string]string
	if json.Unmarshal(data, &read) != nil {
		return book
	}
	for point, source := range read {
		if filepath.IsAbs(point) && source != "" {
			book[filepath.Clean(point)] = source
		}
	}
	return book
}

// saveBook writes the book to `path`, readable by this person alone.
func saveBook(path string, book shareBook) error {
	data, err := json.MarshalIndent(book, "", "  ")
	if err != nil {
		return err
	}
	return writeFile(path, append(data, '\n'), 0o600)
}

// writeFile writes through a temporary file in the same folder and a
// rename, so a reader never sees half of it, making the folder first.
func writeFile(path string, data []byte, mode os.FileMode) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	temp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+".*")
	if err != nil {
		return err
	}
	name := temp.Name()
	defer os.Remove(name)
	if _, err := temp.Write(data); err != nil {
		temp.Close()
		return err
	}
	if err := temp.Chmod(mode); err != nil {
		temp.Close()
		return err
	}
	if err := temp.Close(); err != nil {
		return err
	}
	return os.Rename(name, path)
}
