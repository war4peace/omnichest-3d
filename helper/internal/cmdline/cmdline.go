// Package cmdline builds a Windows command line out of an argument list.
//
// Starting a desktop program, the helper hands os/exec a list and os/exec
// quotes it. Starting a Microsoft Store program, Windows takes ONE string
// (IApplicationActivationManager::ActivateApplication), so the helper has
// to do the quoting itself. It does it with the same algorithm os/exec
// uses - Go's syscall.EscapeArg, copied rather than called because that
// function only exists in a Windows build, and this has to be tested on
// the Linux server the helper is built on. The test vectors are Go's own.
//
// The result is parsed back into the same list by the rules every
// Microsoft C runtime uses (CommandLineToArgvW), which is what
// OrcaSlicer and the rest of the PrusaSlicer family are built with. No
// shell is involved at any point, so nothing in an argument is ever a
// command.
package cmdline

import (
	"strings"
	"unicode/utf16"
)

// Join quotes each argument and separates them with spaces.
func Join(args []string) string {
	quoted := make([]string, len(args))
	for i, arg := range args {
		quoted[i] = Escape(arg)
	}
	return strings.Join(quoted, " ")
}

// Length is how long Join(args) is as Windows counts a command line: in
// UTF-16 code units, so a character outside the Basic Multilingual Plane
// counts two. Windows refuses a line of 32,767 units or more.
func Length(args []string) int {
	return len(utf16.Encode([]rune(Join(args))))
}

// Escape quotes one argument so that it survives as one argument.
func Escape(s string) string {
	if s == "" {
		return `""`
	}
	needsBackslash, hasSpace := false, false
	for i := 0; i < len(s); i++ {
		switch s[i] {
		case '"', '\\':
			needsBackslash = true
		case ' ', '\t':
			hasSpace = true
		}
	}
	if !needsBackslash && !hasSpace {
		return s
	}
	if !needsBackslash {
		return `"` + s + `"`
	}

	var b strings.Builder
	if hasSpace {
		b.WriteByte('"')
	}
	// Backslashes are literal except before a quote, so only a run that
	// ends at a quote - or at the closing quote added here - is doubled.
	slashes := 0
	for i := 0; i < len(s); i++ {
		c := s[i]
		switch c {
		default:
			slashes = 0
		case '\\':
			slashes++
		case '"':
			for ; slashes > 0; slashes-- {
				b.WriteByte('\\')
			}
			b.WriteByte('\\')
		}
		b.WriteByte(c)
	}
	if hasSpace {
		for ; slashes > 0; slashes-- {
			b.WriteByte('\\')
		}
		b.WriteByte('"')
	}
	return b.String()
}
