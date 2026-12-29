package buildinfo

import (
	"runtime"
	"testing"
)

func TestDescribe(t *testing.T) {
	version, built := Version, BuildTime
	t.Cleanup(func() { Version, BuildTime = version, built })

	cases := []struct {
		version, built, want string
	}{
		{"0.0.1+a5e0882", "2026-09-18T09:49:42Z", "Version 0.0.1+a5e0882, built 18 Sep 2026"},
		// A development build has no build time, and says so by leaving
		// the date off rather than printing the zero time's year 1.
		{"dev", "", "Version dev"},
		{"0.0.1+a5e0882", "not a time", "Version 0.0.1+a5e0882"},
	}
	for _, c := range cases {
		Version, BuildTime = c.version, c.built
		if got := Describe(); got != c.want {
			t.Errorf("Describe() with %q, %q = %q, want %q", c.version, c.built, got, c.want)
		}
	}
}

func TestTheUserAgentNamesThePlatform(t *testing.T) {
	saved := Version
	defer func() { Version = saved }()
	Version = "0.1.3+abc1234"
	if got, want := UserAgent(), "OmniChest3D-Helper/0.1.3+abc1234 ("+runtime.GOOS+")"; got != want {
		t.Errorf("%q, want %q", got, want)
	}
}
