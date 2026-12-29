package plaintext

import "testing"

func TestLine(t *testing.T) {
	for _, c := range []struct{ in, want string }{
		{"workbench", "workbench"},
		{"eve\x00x", "eve x"},
		{"a b c", "a b c"},
		{"tab\there\r\nand  spaces ", "tab here and spaces"},
		{"\x00\x01\x1f", ""},
		{"Tools & Toys — Ünïcode 🐉", "Tools & Toys — Ünïcode 🐉"},
	} {
		if got := Line(c.in); got != c.want {
			t.Errorf("Line(%q) = %q, want %q", c.in, got, c.want)
		}
	}
}
