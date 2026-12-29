package cmdline

import "testing"

// Go's own vectors for syscall.EscapeArg (syscall/exec_windows_test.go),
// which this must match exactly - it stands in for that function.
func TestEscapeMatchesGo(t *testing.T) {
	cases := []struct{ in, want string }{
		{``, `""`},
		{`a`, `a`},
		{` `, `" "`},
		{`\`, `\`},
		{`"`, `\"`},
		{`\"`, `\\\"`},
		{`\\"`, `\\\\\"`},
		{`\\ `, `"\\ "`},
		{` \\`, `" \\\\"`},
		{`a `, `"a "`},
		{`C:\`, `C:\`},
		{`C:\Program Files (x32)\Common\`, `"C:\Program Files (x32)\Common\\"`},
		{`C:\Users\Игорь\`, `C:\Users\Игорь\`},
		{`Андрей\file`, `Андрей\file`},
		{`C:\Windows\temp`, `C:\Windows\temp`},
		{`c:\temp\newfile`, `c:\temp\newfile`},
		{`\\?\C:\Windows`, `\\?\C:\Windows`},
		{`\\?\`, `\\?\`},
		{`\\.\C:\Windows\`, `\\.\C:\Windows\`},
		{`\\server\share\file`, `\\server\share\file`},
		{`\\newserver\tempshare\really.txt`, `\\newserver\tempshare\really.txt`},
	}
	for _, c := range cases {
		if got := Escape(c.in); got != c.want {
			t.Errorf("Escape(%q) = %q, want %q", c.in, got, c.want)
		}
	}
}

// What the helper actually sends: the recipe's flag, then a path on the
// share with a space in it, in a folder with a non-ASCII name.
func TestTheLinesTheHelperSends(t *testing.T) {
	cases := []struct {
		args []string
		want string
	}{
		{[]string{"--single-instance", `\\tower\stl_lib\Anime\Base 2.stl`},
			`--single-instance "\\tower\stl_lib\Anime\Base 2.stl"`},
		{[]string{"--single-instance", `V:\3DPrinting\Models\obj_11_Écoulements.stl`},
			`--single-instance V:\3DPrinting\Models\obj_11_Écoulements.stl`},
		{[]string{`V:\A folder\`}, `"V:\A folder\\"`},
		{nil, ``},
	}
	for _, c := range cases {
		if got := Join(c.args); got != c.want {
			t.Errorf("Join(%q) = %q, want %q", c.args, got, c.want)
		}
	}
}

func TestLengthCountsWhatWindowsCounts(t *testing.T) {
	for _, c := range []struct {
		args []string
		want int
	}{
		{[]string{"a"}, 1},
		{[]string{"a b"}, 5},        // quoted: "a b"
		{[]string{"a", "b"}, 3},     // a space between
		{[]string{"é"}, 1},          // one UTF-16 unit, two UTF-8 bytes
		{[]string{"\U0001F600"}, 2}, // outside the BMP: a surrogate pair
	} {
		if got := Length(c.args); got != c.want {
			t.Errorf("Length(%q) = %d, want %d", c.args, got, c.want)
		}
	}
}
