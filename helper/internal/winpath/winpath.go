// Package winpath is Windows path handling written as plain string
// operations, so it behaves the same when its tests run on Linux, where
// path/filepath would apply Linux rules.
//
// The helper builds every path it opens from a folder the user chose and
// segments the server sent. The server is trusted to ask, never to
// command (architecture.md, "The helper"), so each segment is
// checked here before it is joined: nothing may climb out of the folder,
// name a device, or reach an alternate data stream.
package winpath

import (
	"strings"
	"unicode"
)

// Problem is why a segment cannot be used. NotFound marks a name that
// is legal on the server but cannot exist on Windows at all, so the
// helper reports it as a file that is not there rather than as a fault.
type Problem struct {
	NotFound bool
	Reason   string
}

// Characters Windows cannot store in a name. The server's filesystem can.
const unstorable = `*?"<>|`

// Device names Windows resolves anywhere, whatever the extension.
var reserved = map[string]bool{
	"CON": true, "PRN": true, "AUX": true, "NUL": true,
	"CONIN$": true, "CONOUT$": true,
}

func init() {
	for _, prefix := range []string{"COM", "LPT"} {
		for _, n := range []string{"0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "¹", "²", "³"} {
			reserved[prefix+n] = true
		}
	}
}

// CheckSegment returns nil if s can be one element of a path under a
// folder, or why not.
func CheckSegment(s string) *Problem {
	if s == "" {
		return &Problem{Reason: "an empty path element"}
	}
	if strings.Trim(s, ". ") == "" {
		return &Problem{Reason: "a path element made only of dots or spaces"}
	}
	for _, r := range s {
		switch {
		case r == '\\' || r == '/':
			return &Problem{Reason: "a path element containing a slash"}
		case r == ':':
			return &Problem{Reason: "a path element containing a colon"}
		case r == 0 || unicode.IsControl(r):
			return &Problem{Reason: "a path element containing a control character"}
		case strings.ContainsRune(unstorable, r):
			return &Problem{NotFound: true, Reason: "Windows cannot use " + string(r) + " in a name"}
		}
	}
	if strings.HasSuffix(s, ".") || strings.HasSuffix(s, " ") {
		return &Problem{Reason: "a path element ending in a dot or a space"}
	}
	stem := s
	if i := strings.IndexByte(stem, '.'); i >= 0 {
		stem = stem[:i]
	}
	if reserved[strings.ToUpper(strings.TrimRight(stem, " "))] {
		return &Problem{Reason: "a Windows device name (" + s + ")"}
	}
	return nil
}

// ANSIMatches reports whether an ANSI rendering of a path still means
// what the path means - the comparison half of the Files.ANSISafe
// check.
//
// A program whose C runtime builds argv from GetCommandLineA never sees
// the command line this helper composed: it sees Windows' best-fit
// conversion of it, which maps characters with no exact encoding onto
// ones that look similar. On cp1252 and most single-byte pages, U+FF02
// FULLWIDTH QUOTATION MARK becomes a plain `"` - the 2025 "WorstFit"
// class - so a model named `a＂ --load ＼＼tower＼evil.ini ＂b.stl`, which
// CheckSegment accepts because U+FF02 is legal on NTFS, SMB and the
// Linux server, ends the helper's quoting early and hands that program
// five arguments instead of two. Measured with a CommandLineToArgvW-
// rules parser: 2 arguments wide, 5 after best fit, with `--load` and
// the `.ini` among them.
//
// Exact rather than a character list: the tables differ per code page
// (`¥` and `₩` become `\` on cp932 and cp949), so the question asked is
// not "is this character dangerous" but "did the conversion invent a
// quote or a separator". Everything else is allowed through, which is
// what keeps `Drache – groß.stl` openable.
func ANSIMatches(original, converted string) bool {
	return strings.Count(converted, `"`) == strings.Count(original, `"`) &&
		strings.Count(converted, `\`) == strings.Count(original, `\`)
}

// IsUNC reports whether p is a \\host\share path.
func IsUNC(p string) bool {
	return strings.HasPrefix(p, `\\`) && !strings.HasPrefix(p, `\\?\`) && !strings.HasPrefix(p, `\\.\`)
}

// IsDriveAbs reports whether p is an absolute drive path such as C:\x.
func IsDriveAbs(p string) bool {
	return len(p) >= 3 && isLetter(p[0]) && p[1] == ':' && p[2] == '\\'
}

// IsAbs reports whether p is a drive or UNC absolute path.
func IsAbs(p string) bool {
	return IsDriveAbs(p) || IsUNC(p)
}

func isLetter(b byte) bool {
	return ('a' <= b && b <= 'z') || ('A' <= b && b <= 'Z')
}

// Clean turns forward slashes into backslashes and drops trailing
// separators, except the one a drive root needs (C:\). A UNC path keeps
// its leading pair, and a path that starts at a root keeps its one
// leading separator - `\Windows` on Windows, and the server's own
// `/mnt/nas/stl_lib` where that is compared with what it sent.
func Clean(p string) string {
	p = strings.ReplaceAll(p, "/", `\`)
	unc := strings.HasPrefix(p, `\\`)
	rooted := !unc && strings.HasPrefix(p, `\`)
	body := strings.TrimLeft(p, `\`)
	for strings.Contains(body, `\\`) {
		body = strings.ReplaceAll(body, `\\`, `\`)
	}
	body = strings.TrimRight(body, `\`)
	switch {
	case unc:
		return `\\` + body
	case rooted:
		return `\` + body
	}
	if len(body) == 2 && body[1] == ':' && isLetter(body[0]) {
		return body + `\`
	}
	return body
}

// Join joins a folder and segments with backslashes.
func Join(root string, segments ...string) string {
	out := Clean(root)
	for _, s := range segments {
		if s == "" {
			continue
		}
		if strings.HasSuffix(out, `\`) {
			out += s
		} else {
			out += `\` + s
		}
	}
	return out
}

// Base is the last element of p.
func Base(p string) string {
	p = Clean(p)
	if i := strings.LastIndexByte(p, '\\'); i >= 0 {
		return p[i+1:]
	}
	return p
}

// Dir is p without its last element.
func Dir(p string) string {
	p = Clean(p)
	i := strings.LastIndexByte(p, '\\')
	if i < 0 {
		return ""
	}
	if i == 2 && IsDriveAbs(p) {
		return p[:3]
	}
	return p[:i]
}

// Ext is the lower-case extension of the last element, without its dot.
func Ext(name string) string {
	name = Base(name)
	i := strings.LastIndexByte(name, '.')
	if i < 0 {
		return ""
	}
	return strings.ToLower(name[i+1:])
}

// Under reports whether p lies strictly inside root. Windows paths are
// compared without regard to case, and only at a separator, so
// \\host\library2 is not inside \\host\library.
func Under(p, root string) bool {
	p, root = Clean(p), Clean(root)
	prefix := root
	if !strings.HasSuffix(prefix, `\`) {
		prefix += `\`
	}
	return len(p) > len(prefix) && strings.EqualFold(p[:len(prefix)], prefix)
}

// Equal compares two paths the way Windows does, without regard to case.
func Equal(a, b string) bool {
	return strings.EqualFold(Clean(a), Clean(b))
}

// SplitUNC splits \\host\share\rest into its parts. ok is false for
// anything else.
func SplitUNC(p string) (host, share, rest string, ok bool) {
	if !IsUNC(p) {
		return "", "", "", false
	}
	parts := strings.SplitN(strings.TrimPrefix(Clean(p), `\\`), `\`, 3)
	if len(parts) < 2 || parts[0] == "" || parts[1] == "" {
		return "", "", "", false
	}
	if len(parts) == 3 {
		rest = parts[2]
	}
	return parts[0], parts[1], rest, true
}

// Unquote strips one pair of surrounding double quotes.
func Unquote(s string) string {
	s = strings.TrimSpace(s)
	if len(s) >= 2 && s[0] == '"' && s[len(s)-1] == '"' {
		return s[1 : len(s)-1]
	}
	return s
}

// Rules are this package's rules as a value, for the opener, which is
// handed a platform's (opener.Paths): Windows', where every path a
// request names is checked, joined and compared as Windows would.
type Rules struct{}

func (Rules) CheckSegment(segment string) *Problem        { return CheckSegment(segment) }
func (Rules) Join(root string, segments ...string) string { return Join(root, segments...) }
func (Rules) Under(path, root string) bool                { return Under(path, root) }
func (Rules) Dir(path string) string                      { return Dir(path) }
