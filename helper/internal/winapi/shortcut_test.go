package winapi

import "testing"

func TestTheStartMenuEntryIsNamedLikeSettingsApps(t *testing.T) {
	for title, want := range map[string]string{
		"OmniChest 3D helper": "OmniChest 3D helper.lnk",
		`A/B: C*?"<>|\D`:      "AB CD.lnk",
		"Trailing dots...  ":  "Trailing dots.lnk",
		"":                    "OmniChest 3D helper.lnk",
		"\x00\n":              "OmniChest 3D helper.lnk",
	} {
		if got := shortcutName(title); got != want {
			t.Errorf("%q: got %q, want %q", title, got, want)
		}
	}
}
