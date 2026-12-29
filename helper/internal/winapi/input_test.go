package winapi

import (
	"testing"
	"unsafe"
)

func TestTheMouseInputIsLaidOutAsWindowsExpects(t *testing.T) {
	var input mouseInput
	if size := unsafe.Sizeof(input); size != 40 {
		t.Errorf("INPUT is 40 bytes on amd64, this is %d", size)
	}
	if offset := unsafe.Offsetof(input.Dx); offset != 8 {
		t.Errorf("the MOUSEINPUT starts at 8, this is %d", offset)
	}
	if offset := unsafe.Offsetof(input.ExtraInfo); offset != 32 {
		t.Errorf("dwExtraInfo sits at 32, this is %d", offset)
	}
}

func TestOnlyAWindowThatWasNotThereBeforeIsNew(t *testing.T) {
	before := map[uintptr]bool{0x10: true, 0x20: true}
	if got := newWindow(before, []uintptr{0x10, 0x20}); got != 0 {
		t.Errorf("nothing new, but got %#x", got)
	}
	if got := newWindow(before, []uintptr{0x20, 0x30, 0x10, 0x40}); got != 0x30 {
		t.Errorf("the first new one is 0x30, got %#x", got)
	}
	if got := newWindow(before, []uintptr{0, 0x10}); got != 0 {
		t.Errorf("a zero handle is not a window, got %#x", got)
	}
	if got := newWindow(nil, []uintptr{0x50}); got != 0x50 {
		t.Errorf("with nothing before, the first is new, got %#x", got)
	}
}
