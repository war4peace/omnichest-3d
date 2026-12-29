//go:build !darwin

package macdesk

// spell leaves a character as it is where there is no macOS to ask: the
// tests run on the Linux server, and the helper is never built for
// anything but a Mac with this package. The Mac's own spelling is
// tested on the Mac (spelling_darwin_test.go).
func spell(r rune) string { return string(r) }
