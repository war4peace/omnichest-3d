// Package share is a network share's address as computers open it,
// smb://server/share: the address an admin gives a library on the server,
// which the Linux helper asks the desktop to open, the Mac helper opens
// through NetFS, and the Windows helper tries as \\server\share.
package share

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

// Address is one share: the server, by name or address, and the share's
// name.
type Address struct {
	Server string
	Name   string
}

// Parse reads an address as the server sends it, smb://server/share, or
// as a person writes it, //server/share or \\server\share, with one
// separator after it or none. A user name before the server is left out:
// the desktop's own sign-in says who opens it. Anything else is not an
// address.
func Parse(text string) (Address, bool) {
	a, _, ok := parse(text)
	return a, ok
}

// FromServer reads an address the server sent, which the server's own
// parser, share_address.parse, has let through: Parse, but a server's
// name only of letters, digits, dots and hyphens, with no user name
// before it, and a share's name of at most 80 characters with none of
// what Windows and Samba refuse in one. A desktop writes its own records
// in other spellings, a Mac's Bonjour names among them, which Parse still
// reads.
func FromServer(text string) (Address, bool) {
	a, user, ok := parse(text)
	if !ok || user || !serverName.MatchString(a.Server) ||
		utf8.RuneCountInString(a.Name) > maxShareName || strings.ContainsAny(a.Name, notInAShare) {
		return Address{}, false
	}
	return a, true
}

// What share_address.parse allows: a server's name or IPv4 address, and
// SMB's own limit on a share's name and what it cannot hold.
var serverName = regexp.MustCompile(`^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$`)

const (
	maxShareName = 80
	notInAShare  = `/\:*?"<>|`
)

// parse is Parse, and whether a user name came before the server.
func parse(text string) (Address, bool, bool) {
	rest := strings.TrimSpace(text)
	switch {
	case len(rest) >= 6 && strings.EqualFold(rest[:6], "smb://"):
		rest = rest[6:]
	case strings.HasPrefix(rest, "//") || strings.HasPrefix(rest, `\\`):
		rest = rest[2:]
	default:
		return Address{}, false, false
	}
	// One separator may end it: smb://tower/Software/ is the share too.
	if strings.HasSuffix(rest, "/") || strings.HasSuffix(rest, `\`) {
		rest = rest[:len(rest)-1]
	}
	parts := strings.Split(strings.ReplaceAll(rest, `\`, "/"), "/")
	if len(parts) != 2 {
		return Address{}, false, false
	}
	server := parts[0]
	at := strings.LastIndexByte(server, '@')
	if at >= 0 {
		server = server[at+1:]
	}
	a := Address{Server: server, Name: parts[1]}
	if !fit(a.Server) || !fit(a.Name) || strings.ContainsAny(a.Server, ":") {
		return Address{}, false, false
	}
	return a, at >= 0, true
}

// fit is whether a server's or a share's name can be used: not empty,
// and no control character.
func fit(name string) bool {
	if name == "" {
		return false
	}
	for _, r := range name {
		if unicode.IsControl(r) {
			return false
		}
	}
	return true
}

// IsZero is whether no share is named.
func (a Address) IsZero() bool { return a.Server == "" && a.Name == "" }

// URL is the address as a desktop opens it: smb://tower/Software.
func (a Address) URL() string {
	if a.IsZero() {
		return ""
	}
	return "smb://" + a.Server + "/" + a.Name
}

// UNC is the address as Windows opens it: \\tower\Software.
func (a Address) UNC() string {
	if a.IsZero() {
		return ""
	}
	return `\\` + a.Server + `\` + a.Name
}

// Is says whether two addresses name one share. SMB tells no case apart
// in either name, and GNOME's gvfs writes both in lower case.
func (a Address) Is(b Address) bool {
	return !a.IsZero() && strings.EqualFold(a.Server, b.Server) && strings.EqualFold(a.Name, b.Name)
}
