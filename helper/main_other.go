//go:build !windows && !linux && !darwin

// The helper runs on Windows, on Linux desktops and on Macs. This file is
// every other system's, so the module still builds there, and says so.
package main

import (
	"fmt"
	"os"
)

func main() {
	fmt.Fprintln(os.Stderr, "The OmniChest 3D helper runs on Windows, Linux and macOS. Build it with GOOS=windows, GOOS=linux or GOOS=darwin.")
	os.Exit(1)
}
