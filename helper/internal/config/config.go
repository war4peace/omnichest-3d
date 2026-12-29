// Package config keeps what the helper remembers between runs: the
// server it pairs with, a folder for each of its libraries, and the user's
// choices about slicers. The key lives beside it, sealed by whatever Secrets the
// platform provides (DPAPI on Windows).
package config

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"omnichest3d/helper/internal/slicers"
)

// Library is the folder this computer sees one server library at.
type Library struct {
	// ServerRoot is the path the server uses, which the server also
	// sends with every open request. It is what a library is known by.
	ServerRoot string `json:"server_root"`
	// Label is the server's name for the library, as the WebUI shows it,
	// kept for the menu while the server cannot be reached.
	Label string `json:"label,omitempty"`
	// Path is the folder as the user chose it, such as V:\3DPrinting\Models.
	Path string `json:"path"`
	// UNC is the same folder as \\tower\..., when it is a network drive.
	// Opening uses this, because a drive letter belongs to one logon
	// session and the UNC form does not.
	UNC string `json:"unc,omitempty"`
}

// Local is the path to open files through.
func (l Library) Local() string {
	if l.UNC != "" {
		return l.UNC
	}
	return l.Path
}

// Config is the whole file.
type Config struct {
	Server string `json:"server"`
	// KeyServer is the address the saved key was issued BY, which is not
	// always the address the helper is pointed at now. A key is only ever
	// sent to the server that granted it: pointing the helper at another
	// one - a dev server, or a typo onto a neighbour's - used to POST the
	// key straight to it, be answered 401, and throw the key away, so
	// going back to the first server needed a fresh pairing and left a
	// computer listed there that nobody had revoked.
	//
	// Empty means "not recorded", which is what a config written before
	// this existed looks like: the key then belongs to `Server`, and is
	// stamped as such at the next start.
	KeyServer    string `json:"key_server,omitempty"`
	ComputerID   int    `json:"computer_id,omitempty"`
	ComputerName string `json:"computer_name,omitempty"`
	Account      string `json:"account,omitempty"`
	// Libraries is a folder for each server library this computer can see,
	// keyed by ServerRoot.
	Libraries []Library `json:"libraries,omitempty"`
	// Downloads is the folder this computer sees the server's download
	// folder at, found by the helper itself or chosen in its menu. Apart
	// from Libraries, so nothing a library's folder is used for, opening a
	// model above all, can reach it.
	Downloads *Library `json:"downloads,omitempty"`
	// Prints are the folders this computer sees the server's print folders
	// at, found by the helper itself or chosen in its menu. Apart from
	// Libraries for the same reason: a file in one is only ever shown in
	// its folder.
	Prints []Library `json:"prints,omitempty"`
	// Legacy is the one library a helper from before the list kept, under
	// the name it kept it: read into Libraries by Load, and never written
	// again. A helper from before the list drops `libraries` when it next
	// saves - so the list is only ever written by a helper that reads it.
	Legacy *Library `json:"library,omitempty"`
	// SeenLibraries are the server library roots this helper has already
	// told the user about, so a library the server adds is announced once
	// (app.connectedTo).
	SeenLibraries []string `json:"seen_libraries,omitempty"`
	// SeenFailures are the failed tasks on the server this computer has
	// been told about, so each is told once: those the server still lists,
	// forgotten once it does not (activity.News).
	SeenFailures []string `json:"seen_failures,omitempty"`
	// SeenWarnings are the tool's warnings marked to be told that this
	// computer has been told about, each once, kept as SeenFailures are
	// (activity.WarningNews).
	SeenWarnings []string `json:"seen_warnings,omitempty"`
	// SeenNotices are the server's notices this computer has been told,
	// each once, kept as SeenFailures are (activity.NoticeNews).
	SeenNotices []string `json:"seen_notices,omitempty"`
	// SharesAsked are the shares a server said its libraries are on, on a
	// host this computer did not already trust, with the person's answer
	// to whether the helper may look there: each asked once, on Windows,
	// where the helper tries a share itself and Windows signs in to it
	// with the person's own account.
	SharesAsked []ShareAnswer `json:"shares_asked,omitempty"`
	// NotifiedUpdate is the newest helper the server offered that this
	// computer has been told of in a notification, so each build is told
	// once, not again after a restart.
	NotifiedUpdate string           `json:"notified_update,omitempty"`
	Slicers        slicers.Settings `json:"slicers"`
	// OpenBehind leaves what the helper opens behind the window the user
	// is working in, flashing on the taskbar, instead of bringing it to
	// the front (the tray's "Bring opened windows to the front", ticked
	// unless this is set). Stored the other way round so that a file from
	// before the choice existed - which has no such field - reads as the
	// default.
	OpenBehind bool              `json:"open_behind,omitempty"`
	Extra      map[string]string `json:"extra,omitempty"`
}

// ShareAnswer is one share a person was asked about, smb://server/share,
// and whether the helper may look there.
type ShareAnswer struct {
	Address string `json:"address"`
	Look    bool   `json:"look"`
}

// ShareAnswer is the person's answer for the share at `address`, and
// whether they were asked at all. SMB tells no case apart, so neither
// does this.
func (c Config) ShareAnswer(address string) (look, asked bool) {
	for _, answer := range c.SharesAsked {
		if strings.EqualFold(answer.Address, address) {
			return answer.Look, true
		}
	}
	return false, false
}

// AnswerShare keeps the person's answer for the share at `address`, in
// place of any it had.
func (c *Config) AnswerShare(address string, look bool) {
	kept := []ShareAnswer{{Address: address, Look: look}}
	for _, answer := range c.SharesAsked {
		if !strings.EqualFold(answer.Address, address) {
			kept = append(kept, answer)
		}
	}
	c.SharesAsked = kept
}

// BringsToFront is whether what the helper opens comes to the front:
// the default, until the menu says otherwise.
func (c Config) BringsToFront() bool {
	return !c.OpenBehind
}

// LibraryFor is the folder for the server library at `root`, if this
// computer has one.
func (c Config) LibraryFor(root string) (Library, bool) {
	for _, l := range c.Libraries {
		if l.ServerRoot == root && root != "" && l.Local() != "" {
			return l, true
		}
	}
	return Library{}, false
}

// DownloadsFor is the folder for the server's download folder at `root`,
// if this computer has one.
func (c Config) DownloadsFor(root string) (Library, bool) {
	if c.Downloads == nil || root == "" || c.Downloads.ServerRoot != root || c.Downloads.Local() == "" {
		return Library{}, false
	}
	return *c.Downloads, true
}

// PrintsFor is the folder for the server's print folder at `root`, if
// this computer has one.
func (c Config) PrintsFor(root string) (Library, bool) {
	for _, l := range c.Prints {
		if root != "" && l.ServerRoot == root && l.Local() != "" {
			return l, true
		}
	}
	return Library{}, false
}

// SetPrints keeps `l` as the folder for its print folder, in place of any
// it had.
func (c *Config) SetPrints(l Library) {
	var kept []Library
	for _, old := range c.Prints {
		if old.ServerRoot != l.ServerRoot {
			kept = append(kept, old)
		}
	}
	c.Prints = append(kept, l)
}

// Mapped is every library with a folder on this computer.
func (c Config) Mapped() []Library {
	var mapped []Library
	for _, l := range c.Libraries {
		if l.ServerRoot != "" && l.Local() != "" {
			mapped = append(mapped, l)
		}
	}
	return mapped
}

// Folders is every folder this computer has for one of the server's: its
// libraries', the download folder's and the print folders'.
func (c Config) Folders() []string {
	all := append(c.Mapped(), c.Prints...)
	if c.Downloads != nil {
		all = append(all, *c.Downloads)
	}
	var folders []string
	for _, l := range all {
		if l.Local() != "" {
			folders = append(folders, l.Local())
		}
	}
	return folders
}

// SetLibrary keeps `l` as the folder for its ServerRoot, in place of any
// it had, and counts the library as seen.
func (c *Config) SetLibrary(l Library) {
	kept := make([]Library, 0, len(c.Libraries)+1)
	replaced := false
	for _, old := range c.Libraries {
		if old.ServerRoot == l.ServerRoot {
			if !replaced {
				kept = append(kept, l)
				replaced = true
			}
			continue
		}
		kept = append(kept, old)
	}
	if !replaced {
		kept = append(kept, l)
	}
	c.Libraries = kept
	c.See(l.ServerRoot)
}

// HasSeen is whether the user has been told about the library at `root`.
func (c Config) HasSeen(root string) bool {
	for _, seen := range c.SeenLibraries {
		if seen == root {
			return true
		}
	}
	return false
}

// See counts the libraries at `roots` as told about.
func (c *Config) See(roots ...string) {
	for _, root := range roots {
		if root != "" && !c.HasSeen(root) {
			c.SeenLibraries = append(c.SeenLibraries, root)
		}
	}
}

// migrate reads the one library a helper from before the list kept into
// the list, as a library already seen.
func (c *Config) migrate() {
	if c.Legacy == nil {
		return
	}
	if _, ok := c.LibraryFor(c.Legacy.ServerRoot); !ok && c.Legacy.ServerRoot != "" {
		c.Libraries = append([]Library{*c.Legacy}, c.Libraries...)
	}
	c.See(c.Legacy.ServerRoot)
	c.Legacy = nil
}

// KeyFor is the key to send to the server this config names: the saved
// one, or none when it was issued by a different server.
//
// The rule, rather than the place it is applied, because the place is
// Windows-only and this is not: a key goes back only to the server that
// granted it. An empty KeyServer means "not recorded" - a config
// written before the field existed - and is trusted, since the only
// server such a key can have come from is the one still in the file.
func KeyFor(cfg Config, key string) string {
	if key == "" || cfg.KeyServer == "" || cfg.KeyServer == cfg.Server {
		return key
	}
	return ""
}

// KeyIssuer is the server the saved key belongs to - the only one that
// can revoke it: KeyServer, or Server when that was not recorded, the
// same reading KeyFor makes of an empty KeyServer.
func KeyIssuer(cfg Config) string {
	if cfg.KeyServer != "" {
		return cfg.KeyServer
	}
	return cfg.Server
}

// Secrets seals a value so only this user on this computer can read it.
type Secrets interface {
	Protect(plain []byte) ([]byte, error)
	Unprotect(sealed []byte) ([]byte, error)
}

const (
	configName = "config.json"
	keyName    = "key.bin"
	pidName    = "helper.pid"
	logName    = "helper.log"
)

// Store is the helper's folder.
type Store struct {
	dir     string
	secrets Secrets
	mu      sync.Mutex
}

// Open makes the folder if it is not there yet.
func Open(dir string, secrets Secrets) (*Store, error) {
	if dir == "" {
		return nil, errors.New("no folder for the helper's settings")
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	return &Store{dir: dir, secrets: secrets}, nil
}

// Dir is the folder settings are kept in.
func (s *Store) Dir() string { return s.dir }

// LogPath and PIDPath are the other two files the helper keeps.
func (s *Store) LogPath() string { return filepath.Join(s.dir, logName) }
func (s *Store) PIDPath() string { return filepath.Join(s.dir, pidName) }

// Load reads the settings. A missing file is not an error: it is a
// helper that has not been set up yet.
func (s *Store) Load() (Config, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	data, err := os.ReadFile(filepath.Join(s.dir, configName))
	if errors.Is(err, os.ErrNotExist) {
		return Config{}, nil
	}
	if err != nil {
		return Config{}, err
	}
	var c Config
	if err := json.Unmarshal(data, &c); err != nil {
		return Config{}, fmt.Errorf("%s could not be read: %w", configName, err)
	}
	c.migrate()
	return c, nil
}

// Save writes the settings. The old single library is never written:
// whatever was in it is in Libraries by now.
func (s *Store) Save(c Config) error {
	c.migrate()
	data, err := json.MarshalIndent(c, "", "  ")
	if err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.writeFile(configName, append(data, '\n'))
}

// Key is the API key, or "" when there is none. A key that cannot be
// unsealed - after an admin reset the account's password, say - counts
// as none, and the helper asks to pair again.
func (s *Store) Key() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	sealed, err := os.ReadFile(filepath.Join(s.dir, keyName))
	if err != nil {
		return ""
	}
	plain, err := s.secrets.Unprotect(sealed)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(plain))
}

// SetKey seals and stores the key.
func (s *Store) SetKey(key string) error {
	sealed, err := s.secrets.Protect([]byte(key))
	if err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.writeFile(keyName, sealed)
}

// ClearKey forgets the key.
func (s *Store) ClearKey() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	err := os.Remove(filepath.Join(s.dir, keyName))
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	return err
}

// RemoveAll deletes the whole folder, for uninstalling.
func (s *Store) RemoveAll() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return os.RemoveAll(s.dir)
}

// writeFile writes through a temporary file, so a crash or a full disk
// cannot leave half a config behind. The rename is retried because
// antivirus software holds files open for a moment after they are
// written.
func (s *Store) writeFile(name string, data []byte) error {
	final := filepath.Join(s.dir, name)
	tmp, err := os.CreateTemp(s.dir, name+".*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	defer os.Remove(tmpName)
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Chmod(tmpName, 0o600); err != nil {
		return err
	}
	for attempt := 0; ; attempt++ {
		err = os.Rename(tmpName, final)
		if err == nil || attempt == 4 {
			return err
		}
		time.Sleep(time.Duration(attempt+1) * 50 * time.Millisecond)
	}
}
