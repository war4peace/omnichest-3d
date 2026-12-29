package winapi

import "testing"

// TestAReusedExplorerWindowIsBroughtForwardByItsFolder: Explorer shows a
// folder in the window already showing it, which bringForward, looking
// for a new window, never finds; that window is found by its title - the
// folder's name, or its full path, with " - File Explorer" after it on
// Windows 11 - the one nearer the front of two alike.
func TestAReusedExplorerWindowIsBroughtForwardByItsFolder(t *testing.T) {
	titles := map[uintptr]string{
		1: "Downloads",
		2: "mr november - File Explorer",
		3: "MR NOVEMBER",
		4: `Z:\stl_lib\League p1 October 2025\mr november`,
		5: "mr november copy",
	}
	titleOf := func(hwnd uintptr) string { return titles[hwnd] }
	folder := `Z:\stl_lib\League p1 October 2025\mr november`

	cases := []struct {
		name    string
		windows []uintptr
		folder  string
		want    uintptr
	}{
		{"its name, Windows 11", []uintptr{1, 2, 3}, folder, 2},
		{"its name, nearer the front first", []uintptr{3, 2}, folder, 3},
		{"its full path in the title", []uintptr{1, 5, 4}, folder, 4},
		{"a trailing separator", []uintptr{1, 3}, folder + `\`, 3},
		{"a UNC path", []uintptr{1, 2}, `\\TOWER\stl_lib\mr november`, 2},
		{"another folder that starts the same", []uintptr{1, 5}, folder, 0},
		{"none open", nil, folder, 0},
		{"no name to look for", []uintptr{1, 2}, `\\`, 0},
	}
	for _, c := range cases {
		if got := reusedWindow(c.windows, titleOf, c.folder); got != c.want {
			t.Errorf("%s: got %d, want %d", c.name, got, c.want)
		}
	}
}
