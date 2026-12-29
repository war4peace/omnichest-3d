package linuxdesk

import (
	"errors"
	"strings"
	"unicode"
)

// The two desktop entries the helper writes (the freedesktop.org Desktop
// Entry Specification): one in the user's applications, which the app
// grid or the menu shows, and one in autostart, which the session starts
// at login. They say the same, but the second is the one "Start at
// login" turns on and off.

// errUnquotable is a program path a desktop entry cannot carry: a line
// break or another control character would end the line it is on.
var errUnquotable = errors.New("the program's path holds a character a desktop entry cannot carry")

// execField is `program` as the Exec key's one argument. The spec quotes
// an argument in double quotes, inside which a double quote, a backtick,
// `$` and `\` take a backslash; the key's value is then a string, in which a backslash is
// written `\\`; and a `%` is a field code unless doubled. Every path is
// quoted, so none of the characters the spec reserves (a space above all,
// in a home folder's name) can split it. Nothing reads this as a shell
// command: the desktop splits it into an argument list itself.
func execField(program string) (string, error) {
	for _, r := range program {
		if unicode.IsControl(r) {
			return "", errUnquotable
		}
	}
	var quoted strings.Builder
	quoted.WriteByte('"')
	for _, r := range program {
		if strings.ContainsRune("\"`$\\", r) {
			quoted.WriteByte('\\')
		}
		quoted.WriteRune(r)
	}
	quoted.WriteByte('"')
	value := strings.ReplaceAll(quoted.String(), `\`, `\\`)
	return strings.ReplaceAll(value, "%", "%%"), nil
}

// entryValue is a string for a key other than Exec: a backslash is
// written `\\`, and the control characters a line cannot hold become
// spaces.
func entryValue(s string) string {
	s = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return ' '
		}
		return r
	}, s)
	return strings.ReplaceAll(s, `\`, `\\`)
}

// Entry is what a desktop entry of the helper's says.
type Entry struct {
	Name    string
	Comment string
	Program string
	Icon    string
}

// Text is the entry as a file. `autostart` adds what GNOME reads to know
// the entry is switched on.
func (e Entry) Text(autostart bool) (string, error) {
	exec, err := execField(e.Program)
	if err != nil {
		return "", err
	}
	lines := []string{
		"[Desktop Entry]",
		"Type=Application",
		"Version=1.5",
		"Name=" + entryValue(e.Name),
		"Comment=" + entryValue(e.Comment),
		"Exec=" + exec,
		"Icon=" + entryValue(e.Icon),
		"Terminal=false",
		"Categories=Graphics;3DGraphics;",
		"StartupNotify=false",
	}
	if autostart {
		lines = append(lines, "X-GNOME-Autostart-enabled=true")
	}
	return strings.Join(lines, "\n") + "\n", nil
}

// autostartOn reads an autostart entry: on, unless the desktop's own
// settings switched it off. GNOME's and Plasma's do that by writing
// Hidden=true, and GNOME also by X-GNOME-Autostart-enabled=false, into
// the same file; the helper honours both rather than undoing them.
func autostartOn(text string) bool {
	group := ""
	for _, line := range strings.Split(text, "\n") {
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "[") && strings.HasSuffix(line, "]") {
			group = line
			continue
		}
		if group != "[Desktop Entry]" {
			continue
		}
		key, value, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		key, value = strings.TrimSpace(key), strings.TrimSpace(value)
		switch {
		case key == "Hidden" && value == "true":
			return false
		case key == "X-GNOME-Autostart-enabled" && value == "false":
			return false
		}
	}
	return true
}
